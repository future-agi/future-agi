package accountpool

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"hash/fnv"
	"log/slog"
	"maps"
	"net/http"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// SelectRequest describes the criteria for choosing an account from the pool.
type SelectRequest struct {
	Provider        string
	Model           string
	Strategy        Strategy
	PrefixHash      string
	SystemPrompt    string
	Tools           []string
	OpeningMessages []string
	ExcludeIDs      map[string]bool
	// Allowed, when set, limits selection to the accounts it reports true for.
	// It gets the account with its stored credentials, before any refresh. An
	// account whose credentials cannot be read is left out too.
	Allowed func(*SelectedAccount) bool
	// AccountID, when set, pins selection to that one account. It is applied
	// after CanAccess, so a caller can never reach an account it cannot see.
	AccountID string
	// EstimatedTokens / EstimatedUSD are this request's pre-dispatch estimate (max output tokens plus
	// counted prompt tokens, and its price). Select reserves them against the chosen account's caps
	// atomically; an account whose reservation is refused is skipped like a capped one.
	EstimatedTokens int64
	EstimatedUSD    float64
	// Peek only asks for an account that could take the request: nothing is
	// reserved, refreshed, counted or bound to a session.
	Peek bool
}

// ComputePrefixFingerprint computes a deterministic SHA-256 hex digest over the stable prompt prefix
// (system prompt + tools + opening messages) for per-account prompt-cache affinity.
func ComputePrefixFingerprint(systemPrompt string, tools []string, openingMessages []string) string {
	h := sha256.New()
	_, _ = h.Write([]byte("sys:"))
	_, _ = h.Write([]byte(strings.TrimSpace(systemPrompt)))
	for _, tool := range tools {
		_, _ = h.Write([]byte("\x00tool:"))
		_, _ = h.Write([]byte(strings.TrimSpace(tool)))
	}
	for _, msg := range openingMessages {
		_, _ = h.Write([]byte("\x00msg:"))
		_, _ = h.Write([]byte(strings.TrimSpace(msg)))
	}
	return hex.EncodeToString(h.Sum(nil))
}

// SelectedAccount pairs the chosen Account with its decrypted, fresh CredentialMaterial.
type SelectedAccount struct {
	Account              *Account
	Credentials          CredentialMaterial
	HeadroomPct          float64
	StickyAccountHit     bool
	ManagedPromptCaching bool
	// ReservationID is the quota reservation taken for this request ("" when the account has no
	// caps). The caller must Settle it on success or Release it on any failure path.
	ReservationID string
	// ModelKey names the asked model on the account for the quota tracker, "" when none was asked.
	ModelKey string
}

// AttemptResult captures the outcome of one upstream attempt inside ExecuteWithFailover.
type AttemptResult struct {
	StatusCode int
	Headers    http.Header
	TokensUsed int64
	USDUsed    float64
	CacheUsage *CacheUsage
	Retryable  bool
	Err        error
}

type stickyEntry struct {
	accountID string
	expiresAt time.Time
}

// Manager orchestrates the Vault, Store, OAuthManager, QuotaTracker, and Pool Router.
type Manager struct {
	vault   *Vault
	store   Store
	oauth   *OAuthManager
	quota   *QuotaTracker
	now     func() time.Time
	rrIndex atomic.Uint64

	totalSelections atomic.Int64
	totalFailovers  atomic.Int64

	createMu                  sync.Mutex
	restoreMu                 sync.Mutex
	maxAccountsPerWorkspace   int
	maxAccountsGlobal         int
	maxUnverifiedPerWorkspace int
	maxUnverifiedPerUser      int
	maxUnverifiedGlobal       int
	instanceID                string
	refreshInterval           time.Duration

	mu                           sync.RWMutex
	wsSelections                 map[string]int64
	wsFailovers                  map[string]int64
	defaultStrategy              map[string]Strategy // workspaceID -> default strategy
	policies                     map[string]PoolPolicy
	sticky                       map[string]stickyEntry                        // ws|user|scopeKey|prefixHash -> stickyEntry
	oauthClientConfigs           map[string]map[string]StoredOAuthClientConfig // ws -> providerID -> config
	wsLastModelsRefreshAt        map[string]time.Time                          // ws -> last live-verified model refresh timestamp
	wsLastModelsRefreshAttemptAt map[string]time.Time                          // ws -> last model refresh attempt timestamp
	wsLastModelsRefreshError     map[string]string                             // ws -> last model refresh failure reason
	refreshClient                *http.Client
	usageMu                      sync.Mutex
	usageRefresh                 map[string]usageRefreshResult
	usageInflight                map[string]chan struct{}
	usageProbes                  atomic.Bool // EnableUsageProbes
	modelDiscoveryMu             sync.Mutex
	modelDiscoveryCache          map[string]modelDiscoveryResult
	providerBaseOverrides        map[string]string // test-only override for provider /models base URL
	onAccountChanged             func(workspaceID, accountID string)
	onCredentialsRefreshed       func(workspaceID, accountID string, mat CredentialMaterial)
	stopOnce                     sync.Once
	stopCh                       chan struct{}
}

type modelDiscoveryResult struct {
	at     time.Time
	models []string
}

type usageRefreshResult struct {
	at     time.Time
	quota  QuotaSnapshot
	source string
	err    error
}

// NewManager constructs an account pool Manager.
func NewManager(vault *Vault, store Store, oauth *OAuthManager, quota *QuotaTracker) (*Manager, error) {
	if vault == nil {
		var err error
		vault, err = NewVaultFromEnv("")
		if err != nil {
			return nil, err
		}
	}
	if store == nil {
		var err error
		store, err = NewFileStore("")
		if err != nil {
			return nil, err
		}
	}
	if oauth == nil {
		oauth = NewOAuthManager(nil)
	}
	if ps, ok := store.(PendingOAuthStore); ok {
		oauth.SetPendingStore(vault, ps)
	}
	if quota == nil {
		quota = NewQuotaTracker()
	}
	if qs, ok := store.(QuotaStore); ok {
		quota.SetStore(qs)
	}
	policies := make(map[string]PoolPolicy)
	defaultStrategy := make(map[string]Strategy)
	if ps, ok := store.(PolicyStore); ok {
		for ws, pol := range ps.ListPolicies() {
			policies[ws] = pol
			if pol.Strategy != "" {
				defaultStrategy[ws] = pol.Strategy
			}
		}
	}
	oauthCfgs := make(map[string]map[string]StoredOAuthClientConfig)
	if fs, ok := store.(*FileStore); ok {
		fs.mu.RLock()
		for ws, provMap := range fs.oauthClientConfigs {
			cp := make(map[string]StoredOAuthClientConfig, len(provMap))
			for prov, cfg := range provMap {
				cp[prov] = cloneOAuthClientConfig(cfg)
			}
			oauthCfgs[ws] = cp
		}
		fs.mu.RUnlock()
	}
	return &Manager{
		vault:                        vault,
		store:                        store,
		oauth:                        oauth,
		quota:                        quota,
		now:                          time.Now,
		maxAccountsPerWorkspace:      DefaultMaxAccountsPerWorkspace,
		maxAccountsGlobal:            DefaultMaxAccountsGlobal,
		maxUnverifiedPerWorkspace:    DefaultMaxUnverifiedAccountsPerWorkspace,
		maxUnverifiedPerUser:         DefaultMaxUnverifiedAccountsPerUser,
		maxUnverifiedGlobal:          DefaultMaxUnverifiedAccountsGlobal,
		instanceID:                   newAccountID(),
		wsSelections:                 make(map[string]int64),
		wsFailovers:                  make(map[string]int64),
		defaultStrategy:              defaultStrategy,
		policies:                     policies,
		sticky:                       make(map[string]stickyEntry),
		oauthClientConfigs:           oauthCfgs,
		wsLastModelsRefreshAt:        make(map[string]time.Time),
		wsLastModelsRefreshAttemptAt: make(map[string]time.Time),
		wsLastModelsRefreshError:     make(map[string]string),
		refreshClient:                newSSRFSafeHTTPClient(5 * time.Second),
		usageRefresh:                 make(map[string]usageRefreshResult),
		usageInflight:                make(map[string]chan struct{}),
		modelDiscoveryCache:          make(map[string]modelDiscoveryResult),
		stopCh:                       make(chan struct{}),
	}, nil
}

// SetAccountLimits configures the per-workspace and global account count caps.
// Non-positive values keep the existing limit.
func (m *Manager) SetAccountLimits(perWorkspace, global int) {
	m.createMu.Lock()
	defer m.createMu.Unlock()
	if perWorkspace > 0 {
		m.maxAccountsPerWorkspace = perWorkspace
	}
	if global > 0 {
		m.maxAccountsGlobal = global
	}
}

// SetUnverifiedAccountLimits configures the per-workspace and optional global
// caps for unverified connected accounts.
func (m *Manager) SetUnverifiedAccountLimits(perWorkspace, global int) {
	m.createMu.Lock()
	defer m.createMu.Unlock()
	if perWorkspace > 0 {
		m.maxUnverifiedPerWorkspace = perWorkspace
	}
	if global > 0 {
		m.maxUnverifiedGlobal = global
	}
}

// SetUnverifiedAccountPerUserLimit configures the per-user cap on unverified
// connected accounts within a workspace.
func (m *Manager) SetUnverifiedAccountPerUserLimit(perUser int) {
	m.createMu.Lock()
	defer m.createMu.Unlock()
	if perUser > 0 {
		m.maxUnverifiedPerUser = perUser
	}
}

// HasWorkspaceAccounts reports whether workspaceID has at least one connected
// account. Orgs with zero accounts short-circuit pool selection and model listing
// without reading any other tenant's data.
func (m *Manager) HasWorkspaceAccounts(workspaceID string) bool {
	if m == nil || m.store == nil || strings.TrimSpace(workspaceID) == "" {
		return false
	}
	if checker, ok := m.store.(WorkspaceAccountChecker); ok {
		has, err := checker.HasWorkspaceAccounts(workspaceID)
		if err != nil {
			return false
		}
		return has
	}
	if sc, ok := m.store.(StrictCounterStore); ok {
		n, err := sc.CountErr(workspaceID)
		if err != nil {
			return false
		}
		return n > 0
	}
	type counter interface {
		Count(workspaceID string) int
	}
	if c, ok := m.store.(counter); ok {
		return c.Count(workspaceID) > 0
	}
	return len(m.store.List(workspaceID)) > 0
}

func (m *Manager) storeCountStrict(workspaceID string) (int, error) {
	if sc, ok := m.store.(StrictCounterStore); ok {
		return sc.CountErr(workspaceID)
	}
	type counter interface {
		Count(workspaceID string) int
	}
	if c, ok := m.store.(counter); ok {
		return c.Count(workspaceID), nil
	}
	return len(m.store.List(workspaceID)), nil
}

func (m *Manager) storeCountUnverifiedStrict(workspaceID string) (int, error) {
	if sc, ok := m.store.(StrictCounterStore); ok {
		return sc.CountUnverifiedErr(workspaceID)
	}
	type unverifiedCounter interface {
		CountUnverified(workspaceID string) int
	}
	if c, ok := m.store.(unverifiedCounter); ok {
		return c.CountUnverified(workspaceID), nil
	}
	n := 0
	for _, a := range m.store.List(workspaceID) {
		if a != nil && !a.ModelsVerified {
			n++
		}
	}
	return n, nil
}

func (m *Manager) storeCountUnverifiedByUserStrict(workspaceID, ownerUserID string) (int, error) {
	if workspaceID == "" || ownerUserID == "" {
		return 0, nil
	}
	if sc, ok := m.store.(StrictCounterStore); ok {
		return sc.CountUnverifiedByUserErr(workspaceID, ownerUserID)
	}
	n := 0
	for _, a := range m.store.List(workspaceID) {
		if a != nil && !a.ModelsVerified && a.OwnerUserID == ownerUserID {
			n++
		}
	}
	return n, nil
}

func (m *Manager) putAccountWithLimits(acct *Account) error {
	m.createMu.Lock()
	limits := AccountLimits{
		MaxPerWorkspace:           m.maxAccountsPerWorkspace,
		MaxGlobal:                 m.maxAccountsGlobal,
		MaxUnverifiedPerWorkspace: m.maxUnverifiedPerWorkspace,
		MaxUnverifiedPerUser:      m.maxUnverifiedPerUser,
		MaxUnverifiedGlobal:       m.maxUnverifiedGlobal,
	}
	if atomicStore, ok := m.store.(AtomicLimitStore); ok {
		m.createMu.Unlock()
		return atomicStore.PutWithLimits(acct, limits)
	}
	defer m.createMu.Unlock()
	if limits.MaxPerWorkspace > 0 {
		n, err := m.storeCountStrict(acct.WorkspaceID)
		if err != nil {
			return fmt.Errorf("checking workspace account limit: %w", err)
		}
		if n >= limits.MaxPerWorkspace {
			return fmt.Errorf("%w: workspace connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxPerWorkspace)
		}
	}
	if !acct.ModelsVerified {
		if limits.MaxUnverifiedPerWorkspace > 0 {
			n, err := m.storeCountUnverifiedStrict(acct.WorkspaceID)
			if err != nil {
				return fmt.Errorf("checking workspace unverified account limit: %w", err)
			}
			if n >= limits.MaxUnverifiedPerWorkspace {
				return fmt.Errorf("%w: workspace unverified connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxUnverifiedPerWorkspace)
			}
		}
		if limits.MaxUnverifiedPerUser > 0 && acct.OwnerUserID != "" {
			n, err := m.storeCountUnverifiedByUserStrict(acct.WorkspaceID, acct.OwnerUserID)
			if err != nil {
				return fmt.Errorf("checking user unverified account limit: %w", err)
			}
			if n >= limits.MaxUnverifiedPerUser {
				return fmt.Errorf("%w: user unverified connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxUnverifiedPerUser)
			}
		}
		if limits.MaxUnverifiedGlobal > 0 {
			n, err := m.storeCountUnverifiedStrict("")
			if err != nil {
				return fmt.Errorf("checking global unverified account limit: %w", err)
			}
			if n >= limits.MaxUnverifiedGlobal {
				return fmt.Errorf("%w: global unverified connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxUnverifiedGlobal)
			}
		}
	}
	if limits.MaxGlobal > 0 {
		n, err := m.storeCountStrict("")
		if err != nil {
			return fmt.Errorf("checking global account limit: %w", err)
		}
		if n >= limits.MaxGlobal {
			return fmt.Errorf("%w: global connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxGlobal)
		}
	}
	return m.store.Put(acct)
}

// Stop shuts down background tickers and store subscriptions started by the Manager.
func (m *Manager) Stop() {
	if m == nil || m.stopCh == nil {
		return
	}
	m.stopOnce.Do(func() {
		close(m.stopCh)
		if closer, ok := m.store.(interface{ Close() error }); ok {
			_ = closer.Close()
		}
	})
}

// SetOnAccountChanged registers a hook called whenever an account's credentials,
// configuration, or lifecycle changes (create, update, OAuth refresh, delete).
func (m *Manager) SetOnAccountChanged(fn func(workspaceID, accountID string)) {
	m.mu.Lock()
	m.onAccountChanged = fn
	m.mu.Unlock()
}

func (m *Manager) notifyAccountChanged(workspaceID, accountID string) {
	if m == nil || workspaceID == "" || accountID == "" {
		return
	}
	m.mu.RLock()
	fn := m.onAccountChanged
	m.mu.RUnlock()
	if fn != nil {
		fn(workspaceID, accountID)
	}
}

// SetOnCredentialsRefreshed registers a hook invoked whenever OAuth token
// refresh rotates credentials so the control plane can persist the updated
// token material for store-loss durability.
func (m *Manager) SetOnCredentialsRefreshed(fn func(workspaceID, accountID string, mat CredentialMaterial)) {
	m.mu.Lock()
	m.onCredentialsRefreshed = fn
	m.mu.Unlock()
}

func (m *Manager) notifyCredentialsRefreshed(workspaceID, accountID string, mat CredentialMaterial) {
	m.mu.RLock()
	fn := m.onCredentialsRefreshed
	m.mu.RUnlock()
	if fn != nil {
		fn(workspaceID, accountID, mat)
	}
}

// RehydrateAccountPayload holds the decrypted durable mirror of an OAuth account
// fetched from the Django control plane during gateway startup rehydration.
type RehydrateAccountPayload struct {
	ID            string             `json:"id"`
	Provider      string             `json:"provider"`
	Label         string             `json:"label"`
	AuthType      AuthType           `json:"auth_type"`
	Scope         Scope              `json:"scope"`
	Models        []string           `json:"models,omitempty"`
	UserModels    []string           `json:"user_models,omitempty"` // the ones of Models a person chose
	Paused        bool               `json:"paused"`
	BaseURL       string             `json:"base_url,omitempty"`
	OAuthProvider string             `json:"oauth_provider,omitempty"`
	OAuthScopes   []string           `json:"oauth_scopes,omitempty"`
	Priority      int                `json:"priority,omitempty"`
	Weight        int                `json:"weight,omitempty"`
	DailyTokenCap int64              `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap float64            `json:"monthly_usd_cap,omitempty"`
	Credentials   CredentialMaterial `json:"credentials"`
}

// RehydratePolicy restores a durable pool policy from the control plane at startup
// without requiring an interactive UI visit first.
func (m *Manager) RehydratePolicy(workspaceID string, policy PoolPolicy) error {
	ws := strings.TrimSpace(workspaceID)
	if ws == "" {
		return ErrInvalidInput
	}
	def := DefaultPoolPolicy()
	if policy.Strategy == "" {
		policy.Strategy = def.Strategy
	}
	if policy.SoftBalanceCapPct <= 0 {
		policy.SoftBalanceCapPct = def.SoftBalanceCapPct
	}
	if policy.StickyAffinityTTLSec <= 0 {
		policy.StickyAffinityTTLSec = def.StickyAffinityTTLSec
	}
	m.mu.Lock()
	m.policies[ws] = policy
	m.mu.Unlock()
	if ps, ok := m.store.(PolicyStore); ok {
		if err := ps.PutPolicy(ws, policy); err != nil {
			return err
		}
	}
	return nil
}

// RestoreAccount puts back a shared account that the store has lost, under the ID it was
// saved with (RehydrateAccount), for an organization Owner or Admin. An account the store
// still holds stays as it is. A personal account is its owner's and is not restored here.
func (m *Manager) RestoreAccount(caller Caller, ownerUserID string, req RehydrateAccountPayload) (*AccountView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	if !caller.IsAdmin {
		return nil, ErrForbidden
	}
	var err error
	if req.Scope, err = NormalizeScope(req.Scope); err != nil {
		return nil, fmt.Errorf("%w: invalid scope", ErrInvalidInput)
	}
	if req.Scope != ScopeWorkspacePool {
		return nil, ErrForbidden
	}
	if req.AuthType, err = NormalizeAuthType(req.AuthType); err != nil {
		return nil, err
	}
	if strings.TrimSpace(req.Credentials.APIKey) != "" {
		return nil, ErrOAuthOnly
	}
	if req.Credentials.ActiveSecret() == "" {
		return nil, fmt.Errorf("%w: oauth_access_token is required", ErrInvalidInput)
	}
	if err := m.RehydrateAccount(caller.WorkspaceID, ownerUserID, req); err != nil {
		return nil, err
	}
	acct, ok := m.store.Get(strings.TrimSpace(req.ID))
	if !ok {
		return nil, ErrNotFound
	}
	return m.toView(acct), nil
}

// RehydrateAccount restores a durable mirrored account from the control plane at
// startup when the local/Redis pool store does not already hold it.
func (m *Manager) RehydrateAccount(workspaceID, ownerUserID string, req RehydrateAccountPayload) error {
	ws := strings.TrimSpace(workspaceID)
	id := strings.TrimSpace(req.ID)
	if ws == "" || id == "" {
		return ErrInvalidInput
	}
	// One at a time, so that a second restore of the same account finds the first.
	m.restoreMu.Lock()
	defer m.restoreMu.Unlock()
	if held, exists := m.store.Get(id); exists {
		if held.WorkspaceID != ws {
			return ErrForbidden
		}
		return nil
	}
	provider := strings.ToLower(strings.TrimSpace(req.Provider))
	if provider == "" {
		return ErrInvalidInput
	}
	if NormalizeOAuthProviderID(req.OAuthProvider) == "openai-codex" && req.Credentials.ChatGPTAccountID == "" {
		// Codex calls name the ChatGPT account, which a sign-in saved without it
		// still says in its token.
		claims := ExtractOpenAICodexClaims("", req.Credentials.AccessToken)
		if claims.ChatGPTAccountID != "" {
			req.Credentials.ChatGPTAccountID, req.Credentials.PlanType, req.Credentials.Email = claims.ChatGPTAccountID, claims.PlanType, claims.Email
		}
	}
	ct, err := m.vault.Encrypt(ws, id, req.Credentials)
	if err != nil {
		return err
	}
	weight := req.Weight
	if weight <= 0 {
		weight = 1
	}
	scope := req.Scope
	if scope == "" {
		scope = ScopePersonal
	}
	authType := req.AuthType
	if authType == "" {
		authType = AuthTypeOAuth
	}
	oauthProv := strings.TrimSpace(req.OAuthProvider)
	baseURL := strings.TrimRight(strings.TrimSpace(req.BaseURL), "/")
	if len(baseURL) > maxBaseURLLength {
		return fmt.Errorf("%w: base_url exceeds maximum length (%d)", ErrInvalidInput, maxBaseURLLength)
	}
	if baseURL != "" && !IsAllowedProviderBaseURL(provider, authType, oauthProv, baseURL) {
		return fmt.Errorf("%w: base_url override is not allowed for provider %s", ErrInvalidInput, provider)
	}
	var oauthScopes []string
	if len(req.OAuthScopes) > 0 {
		for _, sc := range req.OAuthScopes {
			if trimmed := strings.TrimSpace(sc); trimmed != "" {
				oauthScopes = append(oauthScopes, trimmed)
			}
		}
		if err := validateOAuthScopes(oauthScopes); err != nil {
			return err
		}
	}
	userModels := sanitizeModels(req.UserModels)
	now := m.now()
	acct := &Account{
		ID:             id,
		WorkspaceID:    ws,
		OwnerUserID:    strings.TrimSpace(ownerUserID),
		Provider:       provider,
		Label:          strings.TrimSpace(req.Label),
		AuthType:       authType,
		Scope:          scope,
		Models:         sanitizeModels(req.Models),
		UserModels:     userModels,
		ExplicitModels: len(userModels) > 0,
		Priority:       req.Priority,
		Weight:         weight,
		DailyTokenCap:  req.DailyTokenCap,
		MonthlyUSDCap:  req.MonthlyUSDCap,
		Strategy:       StrategyCacheStickyBalanced,
		Paused:         req.Paused,
		BaseURL:        baseURL,
		OAuthProvider:  oauthProv,
		OAuthScopes:    oauthScopes,
		Ciphertext:     ct,
		KeyFingerprint: MaskSecret(req.Credentials.ActiveSecret()),
		TokenExpiresAt: req.Credentials.ExpiresAt,
		CreatedAt:      now,
		UpdatedAt:      now,

		ChatGPTAccountID: req.Credentials.ChatGPTAccountID,
		PlanType:         req.Credentials.PlanType,
		Email:            req.Credentials.Email,
	}
	if err := m.store.Put(acct); err != nil {
		return err
	}
	m.notifyAccountChanged(ws, id)
	return nil
}

// GetPolicy returns the workspace's active balancing & managed prompt-cache policy.
func (m *Manager) GetPolicy(workspaceID string) PoolPolicy {
	if ps, ok := m.store.(PolicyStore); ok {
		if p, found := ps.GetPolicy(workspaceID); found {
			return p
		}
	}
	m.mu.RLock()
	defer m.mu.RUnlock()
	if p, ok := m.policies[workspaceID]; ok {
		return p
	}
	p := DefaultPoolPolicy()
	if st := m.defaultStrategy[workspaceID]; st != "" {
		p.Strategy = st
	}
	return p
}

// UpdatePolicy updates workspace-wide balancing & managed prompt-cache policy (admin only).
func (m *Manager) UpdatePolicy(caller Caller, req UpdatePolicyRequest) (PoolPolicy, error) {
	if !caller.Valid() {
		return PoolPolicy{}, ErrUnauthenticated
	}
	if !caller.IsAdmin {
		return PoolPolicy{}, ErrForbidden
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	var (
		p  PoolPolicy
		ok bool
	)
	if ps, isPS := m.store.(PolicyStore); isPS {
		p, ok = ps.GetPolicy(caller.WorkspaceID)
	}
	if !ok {
		p, ok = m.policies[caller.WorkspaceID]
	}
	if !ok {
		p = DefaultPoolPolicy()
		if st := m.defaultStrategy[caller.WorkspaceID]; st != "" {
			p.Strategy = st
		}
	}
	if req.Strategy != nil {
		st, err := NormalizeStrategy(*req.Strategy)
		if err != nil {
			return PoolPolicy{}, fmt.Errorf("%w: invalid strategy", ErrInvalidInput)
		}
		p.Strategy = st
	}
	if req.ManagedPromptCaching != nil {
		p.ManagedPromptCaching = *req.ManagedPromptCaching
	}
	if req.SoftBalanceCapPct != nil {
		v := *req.SoftBalanceCapPct
		if v < 10 || v > 100 {
			return PoolPolicy{}, fmt.Errorf("%w: soft_balance_cap_pct must be between 10 and 100", ErrInvalidInput)
		}
		p.SoftBalanceCapPct = round2(v)
	}
	if req.StickyAffinityTTLSec != nil {
		if *req.StickyAffinityTTLSec < 30 || *req.StickyAffinityTTLSec > 86400 {
			return PoolPolicy{}, fmt.Errorf("%w: sticky_affinity_ttl_sec must be between 30 and 86400", ErrInvalidInput)
		}
		p.StickyAffinityTTLSec = *req.StickyAffinityTTLSec
	}
	if req.FallbackToBYOK != nil {
		p.FallbackToBYOK = *req.FallbackToBYOK
	}
	if ps, isPS := m.store.(PolicyStore); isPS {
		if err := ps.PutPolicy(caller.WorkspaceID, p); err != nil {
			return PoolPolicy{}, err
		}
	}
	if p.Strategy != "" {
		m.defaultStrategy[caller.WorkspaceID] = p.Strategy
	}
	m.policies[caller.WorkspaceID] = p
	return p, nil
}

// HoldReason is why no account of a caller can take a request, from the reason
// that waiting helps least with to the one it helps most with.
type HoldReason int

const (
	HoldNone       HoldReason = iota // the caller has no account for the model
	HoldNotAllowed                   // only accounts of providers the key may not use
	HoldReauth                       // needs a new sign-in
	HoldCapped                       // at its own daily or monthly cap until ResetsAt
	HoldResting                      // rate-limited, cooling down or full of calls in flight for Wait
)

// AccountHold is what keeps an account from taking a request.
type AccountHold struct {
	Reason   HoldReason
	Provider string
	Wait     time.Duration
	Cap      string
	ResetsAt time.Time
}

// Hold is why Select found no eligible account for caller and model: of all
// the accounts that match, the hold that waiting helps most with, and the
// shortest wait of those. Paused accounts do not count.
func (m *Manager) Hold(caller Caller, model string, allowed func(provider string) bool) AccountHold {
	var best AccountHold
	wantModel := strings.TrimSpace(model)
	if !caller.Valid() || wantModel == "" || !m.HasWorkspaceAccounts(caller.WorkspaceID) {
		return best
	}
	for _, a := range m.store.List(caller.WorkspaceID) {
		if a == nil || a.Paused || !IsOAuthAuthType(a.AuthType) || !CanAccess(caller, a) || !accountSupportsModel(a, wantModel) {
			continue
		}
		var h AccountHold
		switch {
		case !allowed(a.Provider):
			h.Reason = HoldNotAllowed
		case a.ReauthRequired:
			h = AccountHold{Reason: HoldReauth, Provider: a.Provider}
		default:
			h = m.quota.hold(a, accountModelKey(a, wantModel))
		}
		if h.Reason > best.Reason || (h.Reason == best.Reason && h.Wait < best.Wait) {
			best = h
		}
	}
	return best
}

// RecordUsage records token, spend, and prompt-cache telemetry for an account.
func (m *Manager) RecordUsage(accountID string, usage CacheUsage) {
	if m == nil || m.quota == nil || accountID == "" {
		return
	}
	m.quota.RecordCacheUsage(accountID, usage)
}

// RecordFailover increments per-account, per-workspace, and global failover
// counters when live inference traffic rotates away from a rate-limited or
// failing pooled account.
func (m *Manager) RecordFailover(workspaceID, accountID string) {
	if m == nil || accountID == "" {
		return
	}
	if m.quota != nil {
		m.quota.RecordFailover(accountID)
	}
	m.totalFailovers.Add(1)
	if workspaceID != "" {
		m.mu.Lock()
		m.wsFailovers[workspaceID]++
		m.mu.Unlock()
	}
}

// Vault returns the underlying Vault (primarily for tests).
func (m *Manager) Vault() *Vault { return m.vault }

// OAuth returns the underlying OAuthManager.
func (m *Manager) OAuth() *OAuthManager { return m.oauth }

// Quota returns the underlying QuotaTracker.
func (m *Manager) Quota() *QuotaTracker { return m.quota }

// CanAccess enforces strict Personal vs. Workspace Pool RBAC isolation.
func CanAccess(caller Caller, acct *Account) bool {
	if !caller.Valid() || acct == nil {
		return false
	}
	if acct.WorkspaceID == "" || acct.WorkspaceID != caller.WorkspaceID {
		return false
	}
	switch acct.Scope {
	case ScopePersonal:
		return caller.UserID != "" && caller.UserID == acct.OwnerUserID
	case ScopeWorkspacePool:
		return true
	default:
		return false
	}
}

// CanMutate enforces owner-or-admin RBAC on PATCH / DELETE operations.
// Non-admins can ONLY manage their own personal scope accounts.
func CanMutate(caller Caller, acct *Account) bool {
	if !caller.Valid() || acct == nil {
		return false
	}
	if acct.WorkspaceID == "" || acct.WorkspaceID != caller.WorkspaceID {
		return false
	}
	if caller.IsAdmin {
		// Workspace admins can manage workspace_pool accounts and their own personal accounts,
		// while strictly preserving personal account privacy for other users unless owner.
		if acct.Scope == ScopeWorkspacePool {
			return true
		}
		return caller.UserID != "" && caller.UserID == acct.OwnerUserID
	}
	if acct.Scope != ScopePersonal {
		return false
	}
	return caller.UserID != "" && caller.UserID == acct.OwnerUserID
}

// CreateAccount encrypts credentials with AES-256-GCM + AAD and persists a new pooled account.
func (m *Manager) CreateAccount(caller Caller, req CreateAccountRequest) (*AccountView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	provider := strings.ToLower(strings.TrimSpace(req.Provider))
	if provider == "" {
		return nil, fmt.Errorf("%w: provider is required", ErrInvalidInput)
	}
	defaultOAuthProv := ""
	switch provider {
	case "anthropic-oauth", "claude", "claude-oauth", "claude-pro", "claude-max":
		provider = "anthropic"
		defaultOAuthProv = "anthropic-oauth"
	case "openai-codex", "codex", "chatgpt":
		provider = "openai"
		defaultOAuthProv = "openai-codex"
	}
	if len(provider) > maxProviderLength {
		return nil, fmt.Errorf("%w: provider exceeds maximum length (%d)", ErrInvalidInput, maxProviderLength)
	}
	label := strings.TrimSpace(req.Label)
	if label == "" {
		label = provider + " account"
	}
	if len(label) > maxLabelLength {
		return nil, fmt.Errorf("%w: label exceeds maximum length (%d)", ErrInvalidInput, maxLabelLength)
	}
	if err := validateOAuthScopes(req.OAuthScopes); err != nil {
		return nil, err
	}
	if strings.TrimSpace(req.APIKey) != "" {
		return nil, fmt.Errorf("%w: API keys must be configured on Gateway Providers; Connected Accounts accepts OAuth credentials only", ErrOAuthOnly)
	}
	authType, err := NormalizeAuthType(req.AuthType)
	if err != nil {
		if errors.Is(err, ErrOAuthOnly) {
			return nil, err
		}
		return nil, fmt.Errorf("%w: invalid auth_type", ErrInvalidInput)
	}
	scope, err := NormalizeScope(req.Scope)
	if err != nil {
		return nil, fmt.Errorf("%w: invalid scope", ErrInvalidInput)
	}
	if scope == ScopeWorkspacePool && !caller.IsAdmin {
		return nil, ErrForbidden
	}
	reqOwner := strings.TrimSpace(req.OwnerUserID)
	callerUser := strings.TrimSpace(caller.UserID)
	if reqOwner != "" && reqOwner != callerUser && (callerUser != "" || scope == ScopePersonal) {
		return nil, ErrForbidden
	}
	if scope == ScopePersonal && callerUser == "" {
		return nil, fmt.Errorf("%w: personal scope requires an authenticated user identity", ErrInvalidInput)
	}
	if req.Priority < 0 {
		return nil, fmt.Errorf("%w: priority must be >= 0", ErrInvalidInput)
	}
	if req.DailyTokenCap < 0 {
		return nil, fmt.Errorf("%w: daily_token_cap must be >= 0", ErrInvalidInput)
	}
	if req.MonthlyUSDCap < 0 {
		return nil, fmt.Errorf("%w: monthly_usd_cap must be >= 0", ErrInvalidInput)
	}
	strategy, err := NormalizeStrategy(req.Strategy)
	if err != nil {
		return nil, fmt.Errorf("%w: invalid strategy", ErrInvalidInput)
	}

	if req.Credentials != nil {
		if strings.TrimSpace(req.Credentials.APIKey) != "" {
			return nil, ErrOAuthOnly
		}
		if req.AccessToken == "" {
			req.AccessToken = req.Credentials.AccessToken
		}
		if req.RefreshToken == "" {
			req.RefreshToken = req.Credentials.RefreshToken
		}
		if req.OAuthAccessToken == "" {
			req.OAuthAccessToken = req.Credentials.AccessToken
		}
		if req.OAuthRefreshToken == "" {
			req.OAuthRefreshToken = req.Credentials.RefreshToken
		}
		if req.TokenExpiresAt == nil {
			req.TokenExpiresAt = req.Credentials.ExpiresAt
		}
	}
	accessToken := strings.TrimSpace(req.OAuthAccessToken)
	if accessToken == "" {
		accessToken = strings.TrimSpace(req.AccessToken)
	}
	refreshToken := strings.TrimSpace(req.OAuthRefreshToken)
	if refreshToken == "" {
		refreshToken = strings.TrimSpace(req.RefreshToken)
	}
	oauthProv := strings.TrimSpace(req.OAuthProvider)
	tokenURL := ""
	if IsOAuthAuthType(authType) {
		if oauthProv == "" {
			if defaultOAuthProv != "" {
				oauthProv = defaultOAuthProv
			} else {
				oauthProv = NormalizeOAuthProviderID(provider)
			}
		}
		if spec, ok := BuiltinOAuthProviders()[NormalizeOAuthProviderID(oauthProv)]; ok {
			tokenURL = spec.TokenURL
		}
	}

	mat := CredentialMaterial{
		AccessToken:  accessToken,
		RefreshToken: refreshToken,
		ExpiresAt:    req.TokenExpiresAt,
		TokenURL:     tokenURL,
	}
	if req.Credentials != nil {
		mat.ChatGPTAccountID = strings.TrimSpace(req.Credentials.ChatGPTAccountID)
		mat.PlanType = strings.TrimSpace(req.Credentials.PlanType)
		mat.Email = strings.TrimSpace(req.Credentials.Email)
	}
	if IsOAuthAuthType(authType) && NormalizeOAuthProviderID(oauthProv) == "openai-codex" {
		claims := ExtractOpenAICodexClaims("", accessToken)
		mat.ChatGPTAccountID = claims.ChatGPTAccountID
		mat.PlanType = claims.PlanType
		mat.Email = claims.Email
		if mat.ClientID == "" {
			mat.ClientID = OpenAICodexClientID()
		}
	}
	if IsOAuthAuthType(authType) && NormalizeOAuthProviderID(oauthProv) == "anthropic-oauth" && mat.ClientID == "" {
		mat.ClientID = AnthropicOAuthClientID()
	}
	if mat.ActiveSecret() == "" {
		return nil, fmt.Errorf("%w: oauth_access_token is required", ErrInvalidInput)
	}
	if len(mat.AccessToken) > maxSecretLength || len(mat.RefreshToken) > maxSecretLength {
		return nil, fmt.Errorf("%w: credential exceeds maximum allowed length (%d)", ErrInvalidInput, maxSecretLength)
	}
	baseURL := strings.TrimSpace(req.BaseURL)
	if len(baseURL) > maxBaseURLLength {
		return nil, fmt.Errorf("%w: base_url exceeds maximum length (%d)", ErrInvalidInput, maxBaseURLLength)
	}
	if baseURL != "" && !IsAllowedProviderBaseURL(provider, authType, oauthProv, baseURL) {
		return nil, fmt.Errorf("%w: base_url override is not allowed for OAuth provider %s", ErrInvalidInput, provider)
	}

	var modelsList []string
	explicitModels := len(req.Models) > 0
	if explicitModels {
		modelsList, err = validateModelsForProvider(provider, oauthProv, req.Models)
		if err != nil {
			return nil, err
		}
	} else if IsOAuthAuthType(authType) && NormalizeOAuthProviderID(oauthProv) == "openai-codex" {
		modelsList = codexFallbackModels()
	} else {
		modelsList = DefaultModelsForProvider(provider)
	}
	weight := req.Weight
	if weight <= 0 {
		weight = 1
	}

	id := newAccountID()
	ciphertext, err := m.vault.Encrypt(caller.WorkspaceID, id, mat)
	if err != nil {
		return nil, err
	}

	var userModels []string
	if explicitModels {
		userModels = append([]string(nil), modelsList...)
	}
	now := m.now()
	acct := &Account{
		ID:               id,
		WorkspaceID:      caller.WorkspaceID,
		OwnerUserID:      caller.UserID,
		Provider:         provider,
		Label:            label,
		AuthType:         authType,
		Scope:            scope,
		Models:           modelsList,
		UserModels:       userModels,
		ExplicitModels:   explicitModels,
		ModelsVerified:   false,
		Priority:         req.Priority,
		Weight:           weight,
		DailyTokenCap:    req.DailyTokenCap,
		MonthlyUSDCap:    req.MonthlyUSDCap,
		Strategy:         strategy,
		KeyFingerprint:   MaskSecret(mat.ActiveSecret()),
		BaseURL:          baseURL,
		OAuthProvider:    oauthProv,
		OAuthScopes:      append([]string(nil), req.OAuthScopes...),
		TokenExpiresAt:   req.TokenExpiresAt,
		ChatGPTAccountID: mat.ChatGPTAccountID,
		PlanType:         mat.PlanType,
		Email:            mat.Email,
		Ciphertext:       ciphertext,
		CreatedAt:        now,
		UpdatedAt:        now,
	}
	if err := m.putAccountWithLimits(acct); err != nil {
		return nil, err
	}
	m.notifyAccountChanged(acct.WorkspaceID, acct.ID)
	m.probeUsageInBackground(acct.ID)
	return m.toView(acct), nil
}

// CreateAccountFromOAuth persists an account created from an official OAuth2 PKCE callback.
func (m *Manager) CreateAccountFromOAuth(pending *oauthPendingState, mat CredentialMaterial) (*AccountView, error) {
	if pending == nil {
		return nil, ErrInvalidInput
	}
	modelsList := sanitizeModels(pending.Models)
	explicitModels := len(modelsList) > 0
	if !explicitModels {
		modelsList = DefaultModelsForProvider(pending.Provider)
	}
	if len(modelsList) == 0 {
		modelsList = DefaultModelsForProvider(pending.TargetProv)
	}
	priority := pending.Priority
	if priority < 0 {
		priority = 0
	}
	weight := pending.Weight
	if weight <= 0 {
		weight = 1
	}

	id := newAccountID()
	ciphertext, err := m.vault.Encrypt(pending.WorkspaceID, id, mat)
	if err != nil {
		return nil, err
	}
	var oauthUserModels []string
	if explicitModels {
		oauthUserModels = append([]string(nil), modelsList...)
	}
	baseURL := strings.TrimSpace(pending.BaseURL)
	if baseURL != "" && !IsAllowedProviderBaseURL(pending.TargetProv, AuthTypeOAuth2, pending.Provider, baseURL) {
		return nil, fmt.Errorf("%w: base_url override is not allowed for OAuth provider %s", ErrInvalidInput, pending.TargetProv)
	}
	now := m.now()
	acct := &Account{
		ID:               id,
		WorkspaceID:      pending.WorkspaceID,
		OwnerUserID:      pending.OwnerUserID,
		Provider:         pending.TargetProv,
		Label:            pending.Label,
		AuthType:         AuthTypeOAuth2,
		Scope:            pending.Scope,
		Models:           modelsList,
		UserModels:       oauthUserModels,
		ExplicitModels:   explicitModels,
		ModelsVerified:   false,
		Priority:         priority,
		Weight:           weight,
		DailyTokenCap:    pending.DailyTokenCap,
		MonthlyUSDCap:    pending.MonthlyUSDCap,
		Strategy:         pending.Strategy,
		KeyFingerprint:   MaskSecret(mat.ActiveSecret()),
		BaseURL:          baseURL,
		OAuthProvider:    pending.Provider,
		OAuthScopes:      append([]string(nil), pending.Scopes...),
		TokenExpiresAt:   mat.ExpiresAt,
		ChatGPTAccountID: mat.ChatGPTAccountID,
		PlanType:         mat.PlanType,
		Email:            mat.Email,
		Ciphertext:       ciphertext,
		CreatedAt:        now,
		UpdatedAt:        now,
	}
	if err := m.putAccountWithLimits(acct); err != nil {
		return nil, err
	}
	m.notifyAccountChanged(acct.WorkspaceID, acct.ID)
	m.probeUsageInBackground(acct.ID)
	return m.toView(acct), nil
}

// ListAccounts returns all OAuth accounts accessible to caller (their personal accounts + workspace_pool accounts).
func (m *Manager) ListAccounts(caller Caller) ([]AccountView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	raw := m.store.List(caller.WorkspaceID)
	views := make([]AccountView, 0, len(raw))
	for _, a := range raw {
		if !IsOAuthAuthType(a.AuthType) || !CanAccess(caller, a) {
			continue
		}
		views = append(views, *m.toViewForCaller(caller, a))
	}
	return views, nil
}

// GetAccount returns a single AccountView if caller is authorized to access it.
func (m *Manager) GetAccount(caller Caller, id string) (*AccountView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	acct, ok := m.store.Get(id)
	if !ok || acct.WorkspaceID != caller.WorkspaceID {
		return nil, ErrNotFound
	}
	if !CanAccess(caller, acct) {
		return nil, ErrForbidden
	}
	return m.toViewForCaller(caller, acct), nil
}

// UpdateAccount updates mutable settings (scope, paused, caps, weight, priority, strategy, rotated key).
func (m *Manager) UpdateAccount(caller Caller, id string, req UpdateAccountRequest) (*AccountView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	updatedAcct, err := m.store.Update(id, func(acct *Account) error {
		if acct.WorkspaceID != caller.WorkspaceID {
			return ErrNotFound
		}
		if !CanMutate(caller, acct) {
			return ErrForbidden
		}

		if req.Label != nil {
			if v := strings.TrimSpace(*req.Label); v != "" {
				if len(v) > maxLabelLength {
					return fmt.Errorf("%w: label exceeds maximum length (%d)", ErrInvalidInput, maxLabelLength)
				}
				acct.Label = v
			}
		}
		if req.Scope != nil && strings.TrimSpace(string(*req.Scope)) != "" {
			sc, err := NormalizeScope(*req.Scope)
			if err != nil {
				return fmt.Errorf("%w: invalid scope", ErrInvalidInput)
			}
			if (sc == ScopeWorkspacePool || acct.Scope == ScopeWorkspacePool) && !caller.IsAdmin {
				return ErrForbidden
			}
			if sc == ScopePersonal && acct.OwnerUserID == "" {
				acct.OwnerUserID = caller.UserID
			}
			acct.Scope = sc
		}
		if req.Paused != nil {
			acct.Paused = *req.Paused
		}
		if req.Models != nil {
			validated, err := validateModelsForProvider(acct.Provider, acct.OAuthProvider, req.Models)
			if err != nil {
				return err
			}
			acct.UserModels = append([]string(nil), validated...)
			acct.ExplicitModels = true
			if len(acct.DiscoveredModels) > 0 {
				merged := sanitizeModels(append(append([]string(nil), acct.UserModels...), acct.DiscoveredModels...))
				if len(merged) > maxModelsPerAccount {
					merged = merged[:maxModelsPerAccount]
				}
				acct.Models = merged
			} else {
				acct.Models = validated
			}
		}
		if req.Priority != nil {
			if *req.Priority < 0 {
				return fmt.Errorf("%w: priority must be >= 0", ErrInvalidInput)
			}
			acct.Priority = *req.Priority
		}
		if req.Weight != nil {
			if *req.Weight <= 0 {
				return fmt.Errorf("%w: weight must be positive", ErrInvalidInput)
			}
			acct.Weight = *req.Weight
		}
		if req.DailyTokenCap != nil {
			if *req.DailyTokenCap < 0 {
				return fmt.Errorf("%w: daily_token_cap must be >= 0", ErrInvalidInput)
			}
			acct.DailyTokenCap = *req.DailyTokenCap
		}
		if req.MonthlyUSDCap != nil {
			if *req.MonthlyUSDCap < 0 {
				return fmt.Errorf("%w: monthly_usd_cap must be >= 0", ErrInvalidInput)
			}
			acct.MonthlyUSDCap = *req.MonthlyUSDCap
		}
		if req.Strategy != nil {
			st, err := NormalizeStrategy(*req.Strategy)
			if err != nil {
				return fmt.Errorf("%w: invalid strategy", ErrInvalidInput)
			}
			// Never mutate workspace-wide defaultStrategy from UpdateAccount (P1-1);
			// workspace policy changes are strictly admin-only via UpdatePolicy.
			acct.Strategy = st
		}
		if req.BaseURL != nil {
			baseURL := strings.TrimSpace(*req.BaseURL)
			if len(baseURL) > maxBaseURLLength {
				return fmt.Errorf("%w: base_url exceeds maximum length (%d)", ErrInvalidInput, maxBaseURLLength)
			}
			if baseURL != "" {
				if IsOAuthAuthType(acct.AuthType) {
					return fmt.Errorf("%w: base_url override is not allowed for OAuth accounts", ErrInvalidInput)
				}
				if !IsAllowedProviderBaseURL(acct.Provider, acct.AuthType, acct.OAuthProvider, baseURL) {
					return fmt.Errorf("%w: base_url must use https and an allowed official host for provider %s", ErrInvalidInput, acct.Provider)
				}
			}
			if baseURL != acct.BaseURL {
				// Treat base_url as part of the credential: only the account owner may
				// change it, and the secret must be re-supplied in the same PATCH so a
				// workspace admin cannot repoint base_url to exfiltrate a stored secret.
				if acct.OwnerUserID != "" && caller.UserID != acct.OwnerUserID {
					return ErrForbidden
				}
				if req.APIKey == nil || strings.TrimSpace(*req.APIKey) == "" {
					return fmt.Errorf("%w: changing base_url requires re-supplying api_key", ErrInvalidInput)
				}
				slog.Info("accountpool.base_url_changed",
					"workspace_id", acct.WorkspaceID,
					"account_id", acct.ID,
					"actor_user_id", caller.UserID,
					"provider", acct.Provider,
				)
				acct.BaseURL = baseURL
			}
		}
		if req.APIKey != nil {
			return fmt.Errorf("%w: API keys are not supported on Connected Accounts; manage API keys on Gateway Providers", ErrOAuthOnly)
		}
		acct.UpdatedAt = m.now()
		return nil
	})
	if err != nil {
		return nil, err
	}
	m.notifyAccountChanged(updatedAcct.WorkspaceID, updatedAcct.ID)
	return m.toView(updatedAcct), nil
}

// DeleteAccount deletes and zeroes the encrypted credential (owner/admin only).
func (m *Manager) DeleteAccount(caller Caller, id string) error {
	if !caller.Valid() {
		return ErrUnauthenticated
	}
	acct, ok := m.store.Get(id)
	if !ok || acct.WorkspaceID != caller.WorkspaceID {
		return ErrNotFound
	}
	if !CanMutate(caller, acct) {
		return ErrForbidden
	}
	type durableDeleter interface {
		DeleteDurable(id string) (bool, error)
	}
	if dd, ok := m.store.(durableDeleter); ok {
		if _, err := dd.DeleteDurable(id); err != nil {
			return err
		}
	} else {
		m.store.Delete(id)
	}
	m.quota.Delete(id)
	m.notifyAccountChanged(acct.WorkspaceID, acct.ID)
	return nil
}

// Select chooses the best eligible account for caller according to strategy and decrypts its credentials.
func (m *Manager) Select(ctx context.Context, caller Caller, req SelectRequest) (*SelectedAccount, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	if !m.HasWorkspaceAccounts(caller.WorkspaceID) {
		return nil, ErrNoEligibleAccount
	}
	candidates := m.eligibleCandidates(caller, req)
	if len(candidates) == 0 {
		return nil, ErrNoEligibleAccount
	}
	if req.Peek {
		acct := withoutModelRests(candidates)[0].acct
		mat, err := m.vault.Decrypt(acct.WorkspaceID, acct.ID, acct.Ciphertext)
		return &SelectedAccount{Account: acct, Credentials: mat}, err
	}

	policy := m.GetPolicy(caller.WorkspaceID)
	strategy := req.Strategy
	if strategy == "" {
		strategy = policy.Strategy
	}
	if strategy == "" && candidates[0].acct.Strategy != "" {
		strategy = candidates[0].acct.Strategy
	}
	if strategy == "" {
		strategy = StrategyCacheStickyBalanced
	}

	prefixHash := strings.TrimSpace(req.PrefixHash)
	if prefixHash == "" && (req.SystemPrompt != "" || len(req.Tools) > 0 || len(req.OpeningMessages) > 0) {
		prefixHash = ComputePrefixFingerprint(req.SystemPrompt, req.Tools, req.OpeningMessages)
	}
	scopeKey := strings.ToLower(strings.TrimSpace(req.Provider)) + ":" + strings.ToLower(strings.TrimSpace(req.Model))
	var chosen scoredCandidate
	var stickyHit bool
	reservationID := ""
	for {
		chosen, stickyHit = m.pickCandidateWithAffinity(caller.WorkspaceID, caller.UserID, scopeKey, withoutModelRests(candidates), strategy, prefixHash, policy)
		// reserve the request's estimate atomically before dispatch, so concurrent requests
		// cannot all pass a cap check made on a stale snapshot. A refused account is skipped.
		id, ok := m.quota.Reserve(chosen.acct, req.EstimatedTokens, req.EstimatedUSD)
		if ok {
			reservationID = id
			break
		}
		remaining := candidates[:0:0]
		for _, c := range candidates {
			if c.acct.ID != chosen.acct.ID {
				remaining = append(remaining, c)
			}
		}
		candidates = remaining
		if len(candidates) == 0 {
			return nil, ErrNoEligibleAccount
		}
	}
	mat, err := m.vault.Decrypt(chosen.acct.WorkspaceID, chosen.acct.ID, chosen.acct.Ciphertext)
	if err != nil {
		m.quota.Release(reservationID)
		return nil, err
	}

	// Single-flight OAuth2 token refresh if approaching expiry, re-reading the latest stored credential
	// under the single-flight guard and persisting via atomic Update so deleted accounts are never resurrected.
	if IsOAuthAuthType(chosen.acct.AuthType) && mat.RefreshToken != "" && mat.ExpiresAt != nil && !m.now().Add(defaultRefreshBuffer).Before(*mat.ExpiresAt) {
		acctID := chosen.acct.ID
		wsID := chosen.acct.WorkspaceID
		refreshed, err := m.oauth.EnsureFreshTokenLatest(ctx, acctID, func() (CredentialMaterial, error) {
			latest, ok := m.store.Get(acctID)
			if !ok || latest.WorkspaceID != wsID {
				return CredentialMaterial{}, ErrNotFound
			}
			return m.vault.Decrypt(latest.WorkspaceID, latest.ID, latest.Ciphertext)
		}, func(updated CredentialMaterial) error {
			ct, encErr := m.vault.Encrypt(wsID, acctID, updated)
			if encErr != nil {
				return encErr
			}
			if _, updErr := m.store.Update(acctID, func(cur *Account) error {
				if cur.WorkspaceID != wsID {
					return ErrNotFound
				}
				cur.Ciphertext = ct
				cur.KeyFingerprint = MaskSecret(updated.ActiveSecret())
				cur.TokenExpiresAt = updated.ExpiresAt
				cur.ReauthRequired = false
				cur.UpdatedAt = m.now()
				return nil
			}); updErr != nil {
				return updErr
			}
			m.notifyAccountChanged(wsID, acctID)
			m.notifyCredentialsRefreshed(wsID, acctID, updated)
			return nil
		})
		if err == nil {
			mat = refreshed
		} else {
			// An expired OAuth grant must be visible to callers and excluded from this attempt.
			// Swallowing invalid_grant/401 leaves a poisoned account selected indefinitely.
			msg := strings.ToLower(err.Error())
			if strings.Contains(msg, "invalid_grant") || strings.Contains(msg, "status 401") || strings.Contains(msg, "http 401") {
				_, _ = m.store.Update(acctID, func(cur *Account) error {
					if cur.WorkspaceID != wsID {
						return ErrNotFound
					}
					cur.ReauthRequired = true
					cur.UpdatedAt = m.now()
					return nil
				})
				m.quota.Release(reservationID)
				// Another account may still serve. When none does, the caller is told as for
				// any request without an eligible account (Hold), so its fallback policy
				// applies to this first request too.
				rest := maps.Clone(req.ExcludeIDs)
				if rest == nil {
					rest = make(map[string]bool, 1)
				}
				rest[acctID] = true
				req.ExcludeIDs = rest
				next, nextErr := m.Select(ctx, caller, req)
				if errors.Is(nextErr, ErrNoEligibleAccount) {
					return nil, fmt.Errorf("%w: %w", nextErr, err)
				}
				return next, nextErr
			}
		}
	}

	m.totalSelections.Add(1)
	m.mu.Lock()
	m.wsSelections[caller.WorkspaceID]++
	m.mu.Unlock()
	return &SelectedAccount{
		Account:              chosen.acct,
		Credentials:          mat,
		HeadroomPct:          chosen.headroom,
		StickyAccountHit:     stickyHit,
		ManagedPromptCaching: policy.ManagedPromptCaching,
		ReservationID:        reservationID,
		ModelKey:             accountModelKey(chosen.acct, strings.TrimSpace(req.Model)),
	}, nil
}

// RefreshAccountOAuth forces an immediate single-flight OAuth token refresh for an account.
func (m *Manager) RefreshAccountOAuth(ctx context.Context, caller Caller, id string) (*AccountView, error) {
	view, _, err := m.RefreshAccountOAuthWithMaterial(ctx, caller, id)
	return view, err
}

// RefreshAccountOAuthWithMaterial forces an immediate single-flight OAuth token
// refresh and returns the refreshed CredentialMaterial for trusted control-plane mirroring.
func (m *Manager) RefreshAccountOAuthWithMaterial(ctx context.Context, caller Caller, id string) (*AccountView, CredentialMaterial, error) {
	if !caller.Valid() {
		return nil, CredentialMaterial{}, ErrUnauthenticated
	}
	acct, ok := m.store.Get(id)
	if !ok || acct.WorkspaceID != caller.WorkspaceID {
		return nil, CredentialMaterial{}, ErrNotFound
	}
	if !CanMutate(caller, acct) {
		return nil, CredentialMaterial{}, ErrForbidden
	}
	if !IsOAuthAuthType(acct.AuthType) {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: account is not an OAuth account", ErrInvalidInput)
	}
	mat, err := m.vault.Decrypt(acct.WorkspaceID, acct.ID, acct.Ciphertext)
	if err != nil {
		return nil, CredentialMaterial{}, err
	}
	if acct.OAuthProvider != "" {
		provKey := NormalizeOAuthProviderID(acct.OAuthProvider)
		if provKey != "custom-oidc" {
			if spec, ok := m.oauth.SpecFor(provKey); ok && spec.TokenURL != "" {
				mat.TokenURL = spec.TokenURL
			}
		}
	}
	var updatedAcct *Account
	refreshedMat, err := m.oauth.ForceRefreshTokenLatest(ctx, acct.ID, func() (CredentialMaterial, error) {
		latest, ok := m.store.Get(acct.ID)
		if !ok || latest.WorkspaceID != caller.WorkspaceID {
			return CredentialMaterial{}, ErrNotFound
		}
		latestMat, decErr := m.vault.Decrypt(latest.WorkspaceID, latest.ID, latest.Ciphertext)
		if decErr != nil {
			return CredentialMaterial{}, decErr
		}
		if latest.OAuthProvider != "" {
			provKey := NormalizeOAuthProviderID(latest.OAuthProvider)
			if provKey != "custom-oidc" {
				if spec, ok := m.oauth.SpecFor(provKey); ok && spec.TokenURL != "" {
					latestMat.TokenURL = spec.TokenURL
				}
			}
		}
		return latestMat, nil
	}, func(updated CredentialMaterial) error {
		ct, encErr := m.vault.Encrypt(acct.WorkspaceID, acct.ID, updated)
		if encErr != nil {
			return encErr
		}
		saved, updErr := m.store.Update(acct.ID, func(cur *Account) error {
			if cur.WorkspaceID != caller.WorkspaceID {
				return ErrNotFound
			}
			cur.Ciphertext = ct
			cur.KeyFingerprint = MaskSecret(updated.ActiveSecret())
			cur.TokenExpiresAt = updated.ExpiresAt
			// Fresh tokens from a successful refresh make the account
			// usable again after an upstream 401 flagged it.
			cur.ReauthRequired = false
			cur.UpdatedAt = m.now()
			return nil
		})
		if updErr != nil {
			return updErr
		}
		m.notifyAccountChanged(saved.WorkspaceID, saved.ID)
		m.notifyCredentialsRefreshed(saved.WorkspaceID, saved.ID, updated)
		updatedAcct = saved
		return nil
	})
	if err != nil {
		return nil, CredentialMaterial{}, err
	}
	if updatedAcct == nil {
		updatedAcct = acct
	}
	m.probeUsageInBackground(acct.ID)
	return m.toView(updatedAcct), refreshedMat, nil
}

// SaveOAuthClientConfig encrypts and stores workspace-scoped OAuth app credentials for a provider (admin only).
func (m *Manager) SaveOAuthClientConfig(caller Caller, req OAuthClientConfigRequest) (*OAuthClientConfigView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	if !caller.IsAdmin {
		return nil, ErrForbidden
	}
	provKey := NormalizeOAuthProviderID(req.Provider)
	if provKey == "" {
		return nil, fmt.Errorf("%w: provider is required", ErrInvalidInput)
	}
	clientID := strings.TrimSpace(req.ClientID)
	if clientID == "" {
		return nil, fmt.Errorf("%w: client_id is required", ErrInvalidInput)
	}
	if len(clientID) > maxClientIDLength {
		return nil, fmt.Errorf("%w: client_id exceeds maximum length (%d)", ErrInvalidInput, maxClientIDLength)
	}
	if len(strings.TrimSpace(req.ClientSecret)) > maxSecretLength {
		return nil, fmt.Errorf("%w: client_secret exceeds maximum length (%d)", ErrInvalidInput, maxSecretLength)
	}
	if err := validateOAuthScopes(req.Scopes); err != nil {
		return nil, err
	}
	redirectURI := strings.TrimSpace(req.RedirectURI)
	if len(redirectURI) > maxBaseURLLength {
		return nil, fmt.Errorf("%w: redirect_uri exceeds maximum length (%d)", ErrInvalidInput, maxBaseURLLength)
	}
	if redirectURI != "" && !isSafeOAuthRedirectURI(redirectURI) {
		return nil, fmt.Errorf("%w: redirect_uri must use https and a public host (or localhost)", ErrInvalidInput)
	}
	authURL := strings.TrimSpace(req.AuthURL)
	tokenURL := strings.TrimSpace(req.TokenURL)
	if provKey != "custom-oidc" {
		spec, hasSpec := m.oauth.SpecFor(provKey)
		if authURL != "" && (!hasSpec || authURL != spec.AuthURL) {
			return nil, fmt.Errorf("%w: custom auth_url override is not allowed for built-in provider %s", ErrInvalidInput, provKey)
		}
		if tokenURL != "" && (!hasSpec || tokenURL != spec.TokenURL) {
			return nil, fmt.Errorf("%w: custom token_url override is not allowed for built-in provider %s", ErrInvalidInput, provKey)
		}
		// Never store custom auth/token URL overrides on built-in providers.
		authURL = ""
		tokenURL = ""
	} else {
		if authURL != "" && !isSafeOAuthURL(authURL) {
			return nil, fmt.Errorf("%w: auth_url must use https and a public host", ErrInvalidInput)
		}
		if tokenURL != "" && !isSafeOAuthURL(tokenURL) {
			return nil, fmt.Errorf("%w: token_url must use https and a public host", ErrInvalidInput)
		}
	}

	secret := strings.TrimSpace(req.ClientSecret)
	ct := ""
	if secret != "" {
		var err error
		ct, err = m.vault.Encrypt(caller.WorkspaceID, "oauthcfg:"+provKey, CredentialMaterial{
			ClientID:     clientID,
			ClientSecret: secret,
		})
		if err != nil {
			return nil, err
		}
	}
	now := m.now()
	cfg := StoredOAuthClientConfig{
		Provider:        provKey,
		ClientID:        clientID,
		HasClientSecret: secret != "",
		Ciphertext:      ct,
		RedirectURI:     redirectURI,
		AuthURL:         authURL,
		TokenURL:        tokenURL,
		Scopes:          append([]string(nil), req.Scopes...),
		UpdatedAt:       now,
	}

	m.mu.Lock()
	if m.oauthClientConfigs[caller.WorkspaceID] == nil {
		m.oauthClientConfigs[caller.WorkspaceID] = make(map[string]StoredOAuthClientConfig)
	}
	existing, exists := m.oauthClientConfigs[caller.WorkspaceID][provKey]
	currentCount := len(m.oauthClientConfigs[caller.WorkspaceID])
	if ocs, ok := m.store.(OAuthConfigStore); ok {
		storeList := ocs.ListOAuthClientConfigs(caller.WorkspaceID)
		if len(storeList) > currentCount {
			currentCount = len(storeList)
		}
		if sc, ok2 := ocs.GetOAuthClientConfig(caller.WorkspaceID, provKey); ok2 {
			existing = sc
			exists = true
		}
	}
	if !exists && currentCount >= maxOAuthClientConfigsPerWorkspace {
		m.mu.Unlock()
		return nil, fmt.Errorf("%w: workspace OAuth client config limit reached (%d)", ErrQuotaExceeded, maxOAuthClientConfigsPerWorkspace)
	}
	// Preserve previously saved client_secret ONLY when the caller omitted it on an update
	// AND client_id, auth_url, and token_url are unchanged (Security P0-2).
	if exists && !cfg.HasClientSecret && existing.HasClientSecret {
		if existing.ClientID == cfg.ClientID && existing.AuthURL == cfg.AuthURL && existing.TokenURL == cfg.TokenURL {
			cfg.HasClientSecret = existing.HasClientSecret
			cfg.Ciphertext = existing.Ciphertext
		}
	}
	if ocs, ok := m.store.(OAuthConfigStore); ok {
		if err := ocs.PutOAuthClientConfig(caller.WorkspaceID, cfg); err != nil {
			m.mu.Unlock()
			return nil, err
		}
	}
	m.oauthClientConfigs[caller.WorkspaceID][provKey] = cfg
	m.mu.Unlock()

	return &OAuthClientConfigView{
		Provider:        cfg.Provider,
		ClientID:        cfg.ClientID,
		HasClientSecret: cfg.HasClientSecret,
		RedirectURI:     cfg.RedirectURI,
		AuthURL:         cfg.AuthURL,
		TokenURL:        cfg.TokenURL,
		Scopes:          append([]string(nil), cfg.Scopes...),
		Configured:      true,
		UpdatedAt:       cfg.UpdatedAt,
	}, nil
}

// DeleteOAuthClientConfig removes a workspace OAuth app registration.
func (m *Manager) DeleteOAuthClientConfig(caller Caller, provider string) error {
	if !caller.Valid() {
		return ErrUnauthenticated
	}
	if !caller.IsAdmin {
		return ErrForbidden
	}
	provKey := NormalizeOAuthProviderID(provider)
	if provKey == "" {
		return fmt.Errorf("%w: provider is required", ErrInvalidInput)
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if ocs, ok := m.store.(OAuthConfigStore); ok {
		if err := ocs.DeleteOAuthClientConfig(caller.WorkspaceID, provKey); err != nil {
			return err
		}
	}
	if byProv := m.oauthClientConfigs[caller.WorkspaceID]; byProv != nil {
		delete(byProv, provKey)
	}
	return nil
}

// ListOAuthClientConfigs returns all configured OAuth app configs for caller's workspace (zero secrets).
func (m *Manager) ListOAuthClientConfigs(caller Caller) ([]OAuthClientConfigView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	merged := make(map[string]StoredOAuthClientConfig)
	if ocs, ok := m.store.(OAuthConfigStore); ok {
		for _, cfg := range ocs.ListOAuthClientConfigs(caller.WorkspaceID) {
			merged[cfg.Provider] = cfg
		}
	}
	m.mu.RLock()
	for prov, cfg := range m.oauthClientConfigs[caller.WorkspaceID] {
		if _, exists := merged[prov]; !exists {
			merged[prov] = cfg
		}
	}
	m.mu.RUnlock()
	out := make([]OAuthClientConfigView, 0, len(merged))
	for _, cfg := range merged {
		out = append(out, OAuthClientConfigView{
			Provider:        cfg.Provider,
			ClientID:        cfg.ClientID,
			HasClientSecret: cfg.HasClientSecret,
			RedirectURI:     cfg.RedirectURI,
			AuthURL:         cfg.AuthURL,
			TokenURL:        cfg.TokenURL,
			Scopes:          append([]string(nil), cfg.Scopes...),
			Configured:      cfg.ClientID != "",
			UpdatedAt:       cfg.UpdatedAt,
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Provider < out[j].Provider })
	return out, nil
}

func (m *Manager) getOAuthClientConfig(workspaceID, provKey string) (StoredOAuthClientConfig, bool) {
	// For external shared stores (e.g. RedisStore), always read directly so updates from
	// another replica take effect immediately.
	if ocs, ok := m.store.(OAuthConfigStore); ok {
		if _, isFile := m.store.(*FileStore); !isFile {
			if cfg, found := ocs.GetOAuthClientConfig(workspaceID, provKey); found {
				return cfg, true
			}
		}
	}
	m.mu.RLock()
	cfg, hasCfg := m.oauthClientConfigs[workspaceID][provKey]
	m.mu.RUnlock()
	if hasCfg {
		return cfg, true
	}
	if ocs, ok := m.store.(OAuthConfigStore); ok {
		return ocs.GetOAuthClientConfig(workspaceID, provKey)
	}
	return StoredOAuthClientConfig{}, false
}

// StartOAuthAuthorization fills in any saved workspace OAuth app config and starts authorization.
func (m *Manager) StartOAuthAuthorization(caller Caller, req OAuthStartRequest) (*OAuthStartResponse, error) {
	return m.StartOAuthAuthorizationWithContext(context.Background(), caller, req)
}

// StartOAuthAuthorizationWithContext fills in any saved workspace OAuth app config
// and starts PKCE or RFC 8628 device-code authorization honoring ctx.
func (m *Manager) StartOAuthAuthorizationWithContext(ctx context.Context, caller Caller, req OAuthStartRequest) (*OAuthStartResponse, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	scope, err := NormalizeScope(req.Scope)
	if err != nil {
		return nil, fmt.Errorf("%w: invalid scope", ErrInvalidInput)
	}
	if scope == ScopeWorkspacePool && !caller.IsAdmin {
		return nil, ErrForbidden
	}
	if req.Priority < 0 {
		return nil, fmt.Errorf("%w: priority must be >= 0", ErrInvalidInput)
	}
	if req.DailyTokenCap < 0 {
		return nil, fmt.Errorf("%w: daily_token_cap must be >= 0", ErrInvalidInput)
	}
	if req.MonthlyUSDCap < 0 {
		return nil, fmt.Errorf("%w: monthly_usd_cap must be >= 0", ErrInvalidInput)
	}
	if len(req.Models) > 0 {
		validated, err := validateModelsForProvider("", req.Provider, req.Models)
		if err != nil {
			return nil, err
		}
		req.Models = validated
	}
	provKey := NormalizeOAuthProviderID(req.Provider)
	spec, hasSpec := m.oauth.SpecFor(provKey)
	if provKey != "custom-oidc" && hasSpec {
		// Reject custom auth_url/token_url overrides on built-in providers BEFORE
		// decrypting any saved workspace client_secret.
		if reqAuth := strings.TrimSpace(req.AuthURL); reqAuth != "" && reqAuth != spec.AuthURL {
			return nil, fmt.Errorf("%w: custom auth_url override is not allowed for built-in provider %s", ErrInvalidInput, provKey)
		}
		if reqTok := strings.TrimSpace(req.TokenURL); reqTok != "" && reqTok != spec.TokenURL {
			return nil, fmt.Errorf("%w: custom token_url override is not allowed for built-in provider %s", ErrInvalidInput, provKey)
		}
		req.AuthURL = spec.AuthURL
		req.TokenURL = spec.TokenURL
	}

	wsCfg, hasCfg := m.getOAuthClientConfig(caller.WorkspaceID, provKey)
	if hasCfg {
		reqClientID := strings.TrimSpace(req.ClientID)
		if reqClientID == "" {
			req.ClientID = wsCfg.ClientID
		}
		if strings.TrimSpace(req.RedirectURI) == "" && wsCfg.RedirectURI != "" {
			req.RedirectURI = wsCfg.RedirectURI
		}
		if provKey == "custom-oidc" {
			if strings.TrimSpace(req.AuthURL) == "" && wsCfg.AuthURL != "" {
				req.AuthURL = wsCfg.AuthURL
			}
			if strings.TrimSpace(req.TokenURL) == "" && wsCfg.TokenURL != "" {
				req.TokenURL = wsCfg.TokenURL
			}
		}
		// Never attach a decrypted workspace client_secret unless auth_url, token_url,
		// and client_id match the pinned built-in spec or saved workspace custom-oidc config (Security P0-2).
		canAttachSecret := false
		if provKey == "custom-oidc" {
			canAttachSecret = wsCfg.TokenURL != "" &&
				wsCfg.AuthURL != "" &&
				strings.TrimSpace(req.TokenURL) == wsCfg.TokenURL &&
				strings.TrimSpace(req.AuthURL) == wsCfg.AuthURL &&
				(reqClientID == "" || reqClientID == wsCfg.ClientID)
		} else if hasSpec && spec.TokenURL != "" && spec.AuthURL != "" {
			canAttachSecret = strings.TrimSpace(req.TokenURL) == spec.TokenURL &&
				strings.TrimSpace(req.AuthURL) == spec.AuthURL &&
				(reqClientID == "" || reqClientID == wsCfg.ClientID)
		}
		if canAttachSecret && strings.TrimSpace(req.ClientSecret) == "" && wsCfg.Ciphertext != "" {
			if mat, err := m.vault.Decrypt(caller.WorkspaceID, "oauthcfg:"+provKey, wsCfg.Ciphertext); err == nil {
				req.ClientSecret = mat.ClientSecret
			}
		}
		if len(req.Scopes) == 0 && len(wsCfg.Scopes) > 0 {
			req.Scopes = append([]string(nil), wsCfg.Scopes...)
		}
	}
	return m.oauth.StartAuthorizationWithContext(ctx, caller, req)
}

// ExecuteWithFailover selects eligible accounts and executes fn, failing over in <1ms
// across remaining eligible accounts on HTTP 429 / 529 / 503 or retryable errors.
func (m *Manager) ExecuteWithFailover(
	ctx context.Context,
	caller Caller,
	req SelectRequest,
	fn func(ctx context.Context, sel *SelectedAccount) AttemptResult,
) (*SelectedAccount, AttemptResult, error) {
	if !caller.Valid() {
		return nil, AttemptResult{}, ErrUnauthenticated
	}
	excluded := make(map[string]bool)
	for k, v := range req.ExcludeIDs {
		if v {
			excluded[k] = true
		}
	}

	var lastSel *SelectedAccount
	var lastRes AttemptResult
	attempts := 0

	for {
		if err := ctx.Err(); err != nil {
			return lastSel, lastRes, err
		}
		attemptReq := req
		attemptReq.ExcludeIDs = excluded

		sel, err := m.Select(ctx, caller, attemptReq)
		if err != nil {
			if attempts > 0 {
				return lastSel, lastRes, lastRes.Err
			}
			return nil, AttemptResult{}, err
		}
		attempts++
		lastSel = sel

		res := fn(ctx, sel)
		lastRes = res

		if res.StatusCode > 0 || res.Headers != nil {
			m.quota.ObserveResponse(sel.Account.ID, RestingModel(sel.ModelKey, res.Err), res.StatusCode, res.Headers)
		}
		if res.CacheUsage != nil {
			m.quota.RecordCacheUsage(sel.Account.ID, *res.CacheUsage)
		} else if res.TokensUsed > 0 || res.USDUsed > 0 {
			m.quota.RecordUsage(sel.Account.ID, res.TokensUsed, res.USDUsed)
		}
		// Usage (if any) is recorded above, so the reservation is settled; drop it on every outcome.
		m.quota.Release(sel.ReservationID)

		isRetryableStatus := res.StatusCode == http.StatusTooManyRequests ||
			res.StatusCode == 529 ||
			res.StatusCode == http.StatusServiceUnavailable
		if !res.Retryable && !isRetryableStatus {
			return sel, res, res.Err
		}

		if !isRetryableStatus {
			// Ensure non-HTTP retryable errors also trigger a brief cooldown so concurrent requests avoid it.
			m.quota.SetCooldown(sel.Account.ID, baseCooldownDuration, "retryable_error")
		}

		excluded[sel.Account.ID] = true
		m.quota.RecordFailover(sel.Account.ID)
		m.totalFailovers.Add(1)
		m.mu.Lock()
		m.wsFailovers[caller.WorkspaceID]++
		m.mu.Unlock()
	}
}

// ListPoolModels returns the merged model catalog across caller-accessible pools with live headroom.
func (m *Manager) ListPoolModels(caller Caller) ([]PoolModelSummary, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	if !m.HasWorkspaceAccounts(caller.WorkspaceID) {
		return nil, nil
	}
	raw := m.store.List(caller.WorkspaceID)
	type agg struct {
		provider  string
		quota     QuotaSnapshot
		hasQuota  bool
		total     int
		active    int
		cooling   int
		headroom  float64
		scopes    map[Scope]bool
		authTypes map[string]bool
	}
	byModel := make(map[string]*agg)

	for _, a := range raw {
		if !IsOAuthAuthType(a.AuthType) || !CanAccess(caller, a) || a.Paused {
			continue
		}
		snap := m.quota.Snapshot(a)
		capped := m.quota.IsCapped(a)
		for _, modelID := range a.Models {
			if modelID == "" {
				continue
			}
			entry, ok := byModel[modelID]
			if !ok {
				entry = &agg{
					provider:  a.Provider,
					scopes:    make(map[Scope]bool),
					authTypes: make(map[string]bool),
				}
				byModel[modelID] = entry
			}
			entry.total++
			if m.quota.IsResting(a.ID, accountModelKey(a, modelID)) {
				entry.cooling++
			} else if !capped {
				entry.active++
			}
			// Keep a real snapshot even when all accounts are cooling or exhausted
			// (their headroom is legitimately zero).
			if !entry.hasQuota || snap.HeadroomPct > entry.headroom {
				entry.headroom = snap.HeadroomPct
				entry.quota = snap
				entry.hasQuota = true
			}
			entry.scopes[a.Scope] = true
			entry.authTypes[string(a.AuthType)] = true
		}
	}

	out := make([]PoolModelSummary, 0, len(byModel))
	for id, e := range byModel {
		scopes := make([]Scope, 0, len(e.scopes))
		for s := range e.scopes {
			scopes = append(scopes, s)
		}
		sort.Slice(scopes, func(i, j int) bool { return scopes[i] < scopes[j] })

		auths := make([]string, 0, len(e.authTypes))
		for at := range e.authTypes {
			auths = append(auths, at)
		}
		sort.Strings(auths)

		out = append(out, PoolModelSummary{
			ID:              id,
			Provider:        e.provider,
			AccountCount:    e.total,
			ActiveAccounts:  e.active,
			CoolingAccounts: e.cooling,
			HeadroomPct:     round2(e.headroom),
			Scopes:          scopes,
			AuthTypes:       auths,
			Quota:           e.quota,
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out, nil
}

// HealthSummary returns aggregate pool health metrics for caller's accessible accounts.
func (m *Manager) HealthSummary(caller Caller) (*PoolHealthSummary, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	raw := m.store.List(caller.WorkspaceID)
	policy := m.GetPolicy(caller.WorkspaceID)
	m.mu.RLock()
	wsFailovers := m.wsFailovers[caller.WorkspaceID]
	wsSelections := m.wsSelections[caller.WorkspaceID]
	summary := &PoolHealthSummary{
		WorkspaceID:          caller.WorkspaceID,
		TotalFailovers:       wsFailovers,
		TotalSelections:      wsSelections,
		DefaultStrategy:      policy.Strategy,
		ManagedPromptCaching: policy.ManagedPromptCaching,
		SoftBalanceCapPct:    policy.SoftBalanceCapPct,
	}
	if t, ok := m.wsLastModelsRefreshAt[caller.WorkspaceID]; ok && !t.IsZero() {
		ts := t
		summary.LastModelsRefreshAt = &ts
	}
	if t, ok := m.wsLastModelsRefreshAttemptAt[caller.WorkspaceID]; ok && !t.IsZero() {
		ts := t
		summary.LastModelsRefreshAttemptAt = &ts
	}
	if errMsg := m.wsLastModelsRefreshError[caller.WorkspaceID]; errMsg != "" {
		summary.LastModelsRefreshError = errMsg
	}
	stickyCounts := m.stickySessionCountsLocked(m.now())
	m.mu.RUnlock()

	var headroomSum float64
	var headroomCount int
	modelsSeen := make(map[string]bool)

	for _, a := range raw {
		if !IsOAuthAuthType(a.AuthType) || !CanAccess(caller, a) {
			continue
		}
		summary.TotalAccounts++
		if a.Scope == ScopePersonal {
			summary.PersonalCount++
		} else {
			summary.WorkspaceCount++
		}
		status := m.accountStatus(a)
		switch status {
		case StatusPaused:
			summary.PausedAccounts++
		case StatusCooling:
			summary.CoolingAccounts++
		case StatusCapped:
			summary.CappedAccounts++
		case StatusActive:
			summary.ActiveAccounts++
		}
		snap := m.quota.Snapshot(a)
		summary.TotalCacheReadTokens += snap.CacheReadTokens
		summary.TotalCacheWriteTokens += snap.CacheWriteTokens
		summary.TotalPromptTokens += snap.TotalPromptTokens
		summary.EstimatedCacheSavingsUSD = round4(summary.EstimatedCacheSavingsUSD + snap.EstimatedCacheSavingsUSD)
		summary.TotalStickySessions += stickyCounts[a.ID]
		if status != StatusPaused {
			headroomSum += snap.HeadroomPct
			headroomCount++
			for _, mid := range a.Models {
				if mid != "" {
					modelsSeen[mid] = true
				}
			}
		}
	}
	if headroomCount > 0 {
		summary.HeadroomPct = round2(headroomSum / float64(headroomCount))
	} else {
		summary.HeadroomPct = 100
	}
	if summary.TotalPromptTokens > 0 && summary.TotalCacheReadTokens > 0 {
		summary.CacheHitRatePct = round2(clampPct(float64(summary.TotalCacheReadTokens) / float64(summary.TotalPromptTokens) * 100.0))
	}
	summary.ModelsAvailable = len(modelsSeen)
	return summary, nil
}

type accountRefreshOutcome struct {
	account        *Account
	liveSynced     bool
	staticFallback bool
	failed         bool
	discovered     []string
	errMsg         string
}

func (m *Manager) refreshSingleAccount(ctx context.Context, a *Account) accountRefreshOutcome {
	out := accountRefreshOutcome{account: a}
	if a == nil || a.Paused || !IsOAuthAuthType(a.AuthType) {
		return out
	}
	mat, err := m.vault.Decrypt(a.WorkspaceID, a.ID, a.Ciphertext)
	if err != nil || mat.ActiveSecret() == "" {
		out.failed = true
		out.errMsg = "failed to decrypt account credentials"
		m.recordAccountSyncFailure(a.WorkspaceID, a.ID, out.errMsg)
		return out
	}
	// Refresh expiring OAuth tokens before probing upstream /models so valid refreshable
	// accounts do not spuriously fail with 401.
	if mat.RefreshToken != "" && mat.ExpiresAt != nil && !m.now().Add(defaultRefreshBuffer).Before(*mat.ExpiresAt) {
		acctID := a.ID
		wsID := a.WorkspaceID
		if refreshed, rErr := m.oauth.EnsureFreshTokenLatest(ctx, acctID, func() (CredentialMaterial, error) {
			latest, ok := m.store.Get(acctID)
			if !ok || latest.WorkspaceID != wsID {
				return CredentialMaterial{}, ErrNotFound
			}
			return m.vault.Decrypt(latest.WorkspaceID, latest.ID, latest.Ciphertext)
		}, func(updated CredentialMaterial) error {
			ct, encErr := m.vault.Encrypt(wsID, acctID, updated)
			if encErr != nil {
				return encErr
			}
			_, updErr := m.store.Update(acctID, func(cur *Account) error {
				if cur.WorkspaceID != wsID {
					return ErrNotFound
				}
				cur.Ciphertext = ct
				cur.KeyFingerprint = MaskSecret(updated.ActiveSecret())
				cur.TokenExpiresAt = updated.ExpiresAt
				cur.ReauthRequired = false
				cur.UpdatedAt = m.now()
				return nil
			})
			return updErr
		}); rErr == nil {
			mat = refreshed
		}
	}

	discoveredRaw, isStaticFallback, fetchErr := m.fetchLiveProviderModelsWithCreds(ctx, a, mat)
	discovered := sanitizeModels(discoveredRaw)
	if isStaticFallback {
		out.staticFallback = true
		out.discovered = discovered
		_, _ = m.store.Update(a.ID, func(cur *Account) error {
			if cur.WorkspaceID != a.WorkspaceID || cur.Paused {
				return ErrNotFound
			}
			if !cur.ExplicitModels && len(cur.Models) == 0 && len(discovered) > 0 {
				cur.Models = discovered
			}
			cur.ModelsVerified = false
			cur.LastModelsSyncError = ""
			return nil
		})
		return out
	}
	if fetchErr != nil || len(discovered) == 0 {
		errMsg := "upstream /models returned no models"
		if fetchErr != nil {
			errMsg = fetchErr.Error()
		}
		out.failed = true
		out.errMsg = errMsg
		m.recordAccountSyncFailure(a.WorkspaceID, a.ID, errMsg)
		return out
	}

	now := m.now()
	_, updErr := m.store.Update(a.ID, func(cur *Account) error {
		if cur.WorkspaceID != a.WorkspaceID || cur.Paused {
			return ErrNotFound
		}
		cur.DiscoveredModels = append([]string(nil), discovered...)
		var nextModels []string
		if cur.ExplicitModels {
			userBase := cur.UserModels
			if len(userBase) == 0 {
				userBase = cur.Models
				cur.UserModels = append([]string(nil), cur.Models...)
			}
			nextModels = sanitizeModels(append(append([]string(nil), userBase...), discovered...))
		} else {
			// Replace stale/unverified default catalog entries with the live provider response.
			nextModels = discovered
		}
		if len(nextModels) > maxModelsPerAccount {
			nextModels = nextModels[:maxModelsPerAccount]
		}
		cur.Models = nextModels
		cur.ModelsVerified = true
		ts := now
		cur.LastModelsSyncAt = &ts
		cur.LastModelsSyncError = ""
		cur.ReauthRequired = false
		cur.UpdatedAt = now
		return nil
	})
	if updErr != nil {
		out.failed = true
		out.errMsg = "failed to persist discovered models"
		return out
	}
	out.liveSynced = true
	out.discovered = discovered
	return out
}

func (m *Manager) recordAccountSyncFailure(workspaceID, accountID, errMsg string) {
	_, _ = m.store.Update(accountID, func(cur *Account) error {
		if cur.WorkspaceID != workspaceID {
			return ErrNotFound
		}
		cur.LastModelsSyncError = errMsg
		return nil
	})
}

// RefreshModels discovers live models from connected providers (with bounded concurrency)
// and reports honest sync counts, fallback counts, and sanitized upstream errors.
func (m *Manager) RefreshModels(ctx context.Context, caller Caller) (*ModelsRefreshResult, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	catalog := OfficialProviderCatalog()
	byProvider := make(map[string]*ProviderCatalogEntry, len(catalog))
	for i := range catalog {
		byProvider[catalog[i].ID] = &catalog[i]
	}

	raw := m.store.List(caller.WorkspaceID)
	targets := make([]*Account, 0, len(raw))
	connectedProviders := make(map[string]bool)
	for _, a := range raw {
		if a == nil || !IsOAuthAuthType(a.AuthType) || !CanAccess(caller, a) || a.Paused {
			continue
		}
		connectedProviders[strings.ToLower(strings.TrimSpace(a.Provider))] = true
		// Only refresh and persist models for accounts the caller is authorized to mutate (P1-4).
		if CanMutate(caller, a) {
			targets = append(targets, a)
		}
	}

	outcomes := make([]accountRefreshOutcome, len(targets))
	if len(targets) > 0 {
		sem := make(chan struct{}, 4)
		var wg sync.WaitGroup
		for i, acct := range targets {
			wg.Add(1)
			go func(idx int, a *Account) {
				defer wg.Done()
				sem <- struct{}{}
				defer func() { <-sem }()
				outcomes[idx] = m.refreshSingleAccount(ctx, a)
			}(i, acct)
		}
		wg.Wait()
	}

	liveSynced := 0
	liveFailed := 0
	liveModelsSeen := make(map[string]bool)
	staticModelsSeen := make(map[string]bool)
	refreshErrors := make([]AccountRefreshError, 0)

	for _, o := range outcomes {
		if o.liveSynced {
			liveSynced++
			for _, mid := range o.discovered {
				liveModelsSeen[strings.ToLower(o.account.Provider)+"/"+mid] = true
			}
			if entry, ok := byProvider[strings.ToLower(o.account.Provider)]; ok {
				entry.Models = sanitizeModels(append(entry.Models, o.discovered...))
			}
		} else if o.staticFallback {
			for _, mid := range o.discovered {
				staticModelsSeen[strings.ToLower(o.account.Provider)+"/"+mid] = true
			}
		} else if o.failed {
			liveFailed++
			refreshErrors = append(refreshErrors, AccountRefreshError{
				AccountID: o.account.ID,
				Provider:  o.account.Provider,
				Label:     o.account.Label,
				Error:     o.errMsg,
			})
		}
	}

	now := m.now()
	var lastRefreshedPtr *time.Time
	m.mu.Lock()
	if m.wsLastModelsRefreshAt == nil {
		m.wsLastModelsRefreshAt = make(map[string]time.Time)
	}
	if m.wsLastModelsRefreshAttemptAt == nil {
		m.wsLastModelsRefreshAttemptAt = make(map[string]time.Time)
	}
	if m.wsLastModelsRefreshError == nil {
		m.wsLastModelsRefreshError = make(map[string]string)
	}
	m.wsLastModelsRefreshAttemptAt[caller.WorkspaceID] = now
	if liveSynced > 0 {
		m.wsLastModelsRefreshAt[caller.WorkspaceID] = now
		m.wsLastModelsRefreshError[caller.WorkspaceID] = ""
	} else if liveFailed > 0 {
		m.wsLastModelsRefreshError[caller.WorkspaceID] = refreshErrors[0].Error
	}
	if prev, ok := m.wsLastModelsRefreshAt[caller.WorkspaceID]; ok && !prev.IsZero() {
		ts := prev
		lastRefreshedPtr = &ts
	}
	m.mu.Unlock()

	pooledModels, _ := m.ListPoolModels(caller)
	catalogModels := make(map[string]bool)
	for _, p := range catalog {
		for _, mid := range p.Models {
			catalogModels[p.ID+"/"+mid] = true
		}
	}

	return &ModelsRefreshResult{
		LastRefreshedAt:        lastRefreshedPtr,
		LastAttemptAt:          now,
		ModelCount:             len(pooledModels),
		LiveModelCount:         len(liveModelsSeen),
		StaticFallbackCount:    len(staticModelsSeen),
		CatalogModelCount:      len(catalogModels),
		ProviderCount:          len(catalog),
		ConnectedProviderCount: len(connectedProviders),
		LiveSynced:             liveSynced,
		LiveFailed:             liveFailed,
		Errors:                 refreshErrors,
		Providers:              catalog,
		Models:                 pooledModels,
	}, nil
}

// StartModelRefreshTicker periodically refreshes connected account models and
// sweeps expired OAuth pending states in the background (default 30m model tick,
// 1m pending state sweep). Timestamps are recorded per workspace only when at
// least one connected account in that workspace is actually live-synced.
func (m *Manager) StartModelRefreshTicker(ctx context.Context, interval time.Duration) {
	if interval <= 0 {
		interval = 30 * time.Minute
	}
	m.mu.Lock()
	m.refreshInterval = interval
	m.mu.Unlock()
	stopCh := m.stopCh
	go func() {
		ticker := time.NewTicker(interval)
		sweepTicker := time.NewTicker(time.Minute)
		defer ticker.Stop()
		defer sweepTicker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-stopCh:
				return
			case <-sweepTicker.C:
				if m.oauth != nil {
					m.oauth.SweepExpired()
				}
			case <-ticker.C:
				m.refreshAllLiveAccounts(ctx)
			}
		}
	}()
}

// refreshAllLiveAccounts elects a single leader replica when backed by a shared
// store and refreshes active connected OAuth accounts strictly per workspace.
func (m *Manager) refreshAllLiveAccounts(ctx context.Context) {
	if m == nil || m.store == nil || m.vault == nil {
		return
	}
	if rc, ok := m.store.(RefreshCoordinator); ok {
		m.mu.RLock()
		interval := m.refreshInterval
		m.mu.RUnlock()
		ttl := interval / 2
		if ttl < 5*time.Second {
			ttl = 5 * time.Second
		}
		if ttl > 5*time.Minute {
			ttl = 5 * time.Minute
		}
		leader, err := rc.TryAcquireRefreshLeader(ctx, m.instanceID, ttl)
		if err != nil || !leader {
			return
		}
		wss, err := rc.ListWorkspaces(ctx)
		if err != nil {
			return
		}
		for _, ws := range wss {
			if ctx.Err() != nil {
				return
			}
			m.refreshWorkspaceAccounts(ctx, ws, m.store.List(ws))
		}
		return
	}
	accounts := m.store.List("")
	byWS := make(map[string][]*Account)
	for _, a := range accounts {
		if a == nil || a.WorkspaceID == "" {
			continue
		}
		byWS[a.WorkspaceID] = append(byWS[a.WorkspaceID], a)
	}
	for ws, wsAccounts := range byWS {
		if ctx.Err() != nil {
			return
		}
		m.refreshWorkspaceAccounts(ctx, ws, wsAccounts)
	}
}

func (m *Manager) refreshWorkspaceAccounts(ctx context.Context, workspaceID string, accounts []*Account) {
	targets := make([]*Account, 0, len(accounts))
	for _, a := range accounts {
		if a == nil || a.Paused || !IsOAuthAuthType(a.AuthType) {
			continue
		}
		targets = append(targets, a)
	}
	if len(targets) == 0 {
		return
	}

	outcomes := make([]accountRefreshOutcome, len(targets))
	sem := make(chan struct{}, 4)
	var wg sync.WaitGroup
	for i, acct := range targets {
		wg.Add(1)
		go func(idx int, a *Account) {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			outcomes[idx] = m.refreshSingleAccount(ctx, a)
		}(i, acct)
	}
	wg.Wait()

	now := m.now()
	liveSynced := false
	attempted := false
	var errMsg string
	for _, o := range outcomes {
		if o.account == nil {
			continue
		}
		attempted = true
		if o.liveSynced {
			liveSynced = true
		} else if o.failed && errMsg == "" {
			errMsg = o.errMsg
		}
	}
	if !attempted {
		return
	}

	m.mu.Lock()
	if m.wsLastModelsRefreshAt == nil {
		m.wsLastModelsRefreshAt = make(map[string]time.Time)
	}
	if m.wsLastModelsRefreshAttemptAt == nil {
		m.wsLastModelsRefreshAttemptAt = make(map[string]time.Time)
	}
	if m.wsLastModelsRefreshError == nil {
		m.wsLastModelsRefreshError = make(map[string]string)
	}
	m.wsLastModelsRefreshAttemptAt[workspaceID] = now
	if liveSynced {
		m.wsLastModelsRefreshAt[workspaceID] = now
		m.wsLastModelsRefreshError[workspaceID] = ""
	} else if errMsg != "" {
		m.wsLastModelsRefreshError[workspaceID] = errMsg
	}
	m.mu.Unlock()
}

// maxModelsResponseBytes bounds a provider's model list. OpenRouter's is over 1 MB.
const maxModelsResponseBytes = 4 << 20

func (m *Manager) fetchLiveProviderModels(ctx context.Context, acct *Account, secret string) ([]string, bool, error) {
	return m.fetchLiveProviderModelsWithCreds(ctx, acct, CredentialMaterial{AccessToken: secret})
}

func (m *Manager) fetchLiveProviderModelsWithCreds(ctx context.Context, acct *Account, creds CredentialMaterial) ([]string, bool, error) {
	secret := creds.ActiveSecret()
	if acct == nil || secret == "" {
		return nil, false, errors.New("missing account credentials")
	}
	if IsCodexOAuthAccount(acct, creds) {
		// Codex OAuth exposes model discovery through the ChatGPT backend. Cache
		// successful discovery briefly so refresh storms do not hammer upstream.
		m.modelDiscoveryMu.Lock()
		if cached, ok := m.modelDiscoveryCache[acct.ID]; ok && m.now().Sub(cached.at) < 5*time.Minute && len(cached.models) > 0 {
			out := append([]string(nil), cached.models...)
			m.modelDiscoveryMu.Unlock()
			return out, false, nil
		}
		m.modelDiscoveryMu.Unlock()
		if m.refreshClient == nil {
			return codexFallbackModels(), true, nil
		}
		ctx2, cancel := context.WithTimeout(ctx, 5*time.Second)
		defer cancel()
		modelsURL := codexModelsURL(codexBackendBase)
		if m.providerBaseOverrides != nil {
			if ov := strings.TrimRight(strings.TrimSpace(m.providerBaseOverrides["openai-codex"]), "/"); ov != "" {
				modelsURL = codexModelsURL(ov)
			}
		}
		req, reqErr := http.NewRequestWithContext(ctx2, http.MethodGet, modelsURL, nil)
		if reqErr != nil {
			return codexFallbackModels(), true, reqErr
		}
		req.Header.Set("Accept", "application/json")
		req.Header.Set("Authorization", "Bearer "+secret)
		req.Header.Set("originator", codexOriginatorHeader)
		req.Header.Set("User-Agent", codexUserAgent())
		if id := strings.TrimSpace(acct.ChatGPTAccountID); id != "" {
			req.Header.Set("ChatGPT-Account-Id", id)
		} else if id := strings.TrimSpace(creds.ChatGPTAccountID); id != "" {
			req.Header.Set("ChatGPT-Account-Id", id)
		}
		resp, reqErr := m.refreshClient.Do(req)
		if reqErr != nil {
			return codexFallbackModels(), true, reqErr
		}
		defer resp.Body.Close()
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			return codexFallbackModels(), true, fmt.Errorf("codex models returned %w", refusalOf(acct, "models", resp))
		}
		body, reqErr := answer.Read(ctx2, resp, maxModelsResponseBytes)
		if reqErr != nil {
			return codexFallbackModels(), true, reqErr
		}
		type codexModel struct {
			ID             string `json:"id"`
			Slug           string `json:"slug"`
			Name           string `json:"name"`
			Visibility     string `json:"visibility"`
			SupportedInAPI *bool  `json:"supported_in_api"`
		}
		var payload struct {
			Data   []codexModel `json:"data"`
			Models []codexModel `json:"models"`
		}
		if reqErr = answer.Unmarshal(ctx2, body, &payload); reqErr != nil {
			return codexFallbackModels(), true, reqErr
		}
		var out []string
		for _, item := range append(payload.Data, payload.Models...) {
			// Internal models (codex-auto-review) are listed as hidden.
			if strings.EqualFold(strings.TrimSpace(item.Visibility), "hide") || (item.SupportedInAPI != nil && !*item.SupportedInAPI) {
				continue
			}
			id := strings.TrimSpace(item.ID)
			if id == "" {
				id = strings.TrimSpace(item.Slug)
			}
			if id == "" {
				id = strings.TrimPrefix(strings.TrimSpace(item.Name), "models/")
			}
			if id != "" {
				out = append(out, id)
			}
		}
		out = sanitizeModels(out)
		if len(out) == 0 {
			return codexFallbackModels(), true, fmt.Errorf("codex models returned no valid model IDs")
		}
		if len(out) > maxModelsPerAccount {
			out = out[:maxModelsPerAccount]
		}
		m.modelDiscoveryMu.Lock()
		m.modelDiscoveryCache[acct.ID] = modelDiscoveryResult{at: m.now(), models: append([]string(nil), out...)}
		m.modelDiscoveryMu.Unlock()
		return out, false, nil
	}
	if IsGitHubCopilotOAuthAccount(acct, creds) {
		// GitHub OAuth tokens require Copilot token exchange rather than a direct /models call.
		return DefaultModelsForProvider("github-models"), true, nil
	}
	if m.refreshClient == nil {
		return nil, false, errors.New("model refresh HTTP client unavailable")
	}
	prov := strings.ToLower(strings.TrimSpace(acct.Provider))
	base := ""
	usedOverride := false
	m.mu.RLock()
	if m.providerBaseOverrides != nil {
		if ov := strings.TrimRight(strings.TrimSpace(m.providerBaseOverrides[prov]), "/"); ov != "" {
			base = ov
			usedOverride = true
		}
	}
	m.mu.RUnlock()

	var extraHeaders map[string]string
	if !usedOverride && IsOAuthAuthType(acct.AuthType) {
		cfg := ResolveOAuthInferenceConfig(acct, creds)
		base = strings.TrimRight(strings.TrimSpace(cfg.BaseURL), "/")
		extraHeaders = cfg.Headers
		if base != "" {
			switch cfg.APIFormat {
			case "anthropic":
				if !strings.HasSuffix(base, "/v1") {
					base += "/v1"
				}
			case "gemini":
				if !strings.HasSuffix(base, "/v1beta") && !strings.HasSuffix(base, "/v1") {
					base += "/v1beta"
				}
			}
		}
	}
	if base == "" {
		for _, p := range OfficialProviderCatalog() {
			if p.ID == prov {
				base = strings.TrimRight(p.DefaultBase, "/")
				break
			}
		}
	}
	if base == "" {
		return nil, false, fmt.Errorf("provider %s has no configured /models endpoint", prov)
	}
	if !isSafeOAuthURL(base) {
		return nil, false, errors.New("provider /models endpoint rejected by SSRF guard")
	}
	endpoint := base + "/models"
	reqCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, false, errors.New("failed to construct /models request")
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Authorization", "Bearer "+secret)
	for k, v := range extraHeaders {
		req.Header.Set(k, v)
	}
	if canonicalCatalogProvider(prov) == "anthropic" {
		req.Header.Set("anthropic-version", "2023-06-01")
		if IsOAuthAuthType(acct.AuthType) {
			req.Header.Set("anthropic-beta", AnthropicOAuthBetaHeader)
		}
	}
	resp, err := m.refreshClient.Do(req)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(reqCtx.Err(), context.DeadlineExceeded) {
			return nil, false, errors.New("upstream /models request timed out")
		}
		return nil, false, errors.New("upstream /models request failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, false, fmt.Errorf("upstream /models returned %w", refusalOf(acct, "models", resp))
	}
	body, err := answer.Read(reqCtx, resp, maxModelsResponseBytes)
	if err != nil {
		return nil, false, errors.New("failed to read upstream /models response")
	}
	var payload struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
		Models []struct {
			Name string `json:"name"`
			ID   string `json:"id"`
		} `json:"models"`
	}
	if err := answer.Unmarshal(reqCtx, body, &payload); err != nil {
		return nil, false, errors.New("upstream /models returned invalid JSON")
	}
	out := make([]string, 0, len(payload.Data)+len(payload.Models))
	for _, d := range payload.Data {
		if id := strings.TrimSpace(d.ID); id != "" {
			out = append(out, id)
		}
	}
	for _, gm := range payload.Models {
		id := strings.TrimSpace(gm.ID)
		if id == "" {
			id = strings.TrimPrefix(strings.TrimSpace(gm.Name), "models/")
		}
		if id != "" {
			out = append(out, id)
		}
	}
	out = sanitizeModels(out)
	if len(out) == 0 {
		return nil, false, errors.New("upstream /models returned no valid model IDs")
	}
	if len(out) > maxModelsPerAccount {
		out = out[:maxModelsPerAccount]
	}
	return out, false, nil
}

type scoredCandidate struct {
	acct     *Account
	headroom float64
	// modelRests is set when a rate limit rests another model of the account.
	modelRests bool
}

// withoutModelRests is the candidates on which no model rests, or all of them
// when there is none: a provider's limit on one model can be the whole
// account's, so such an account comes last.
func withoutModelRests(candidates []scoredCandidate) []scoredCandidate {
	free := make([]scoredCandidate, 0, len(candidates))
	for _, c := range candidates {
		if !c.modelRests {
			free = append(free, c)
		}
	}
	if len(free) == 0 {
		return candidates
	}
	return free
}

func (m *Manager) eligibleCandidates(caller Caller, req SelectRequest) []scoredCandidate {
	raw := m.store.List(caller.WorkspaceID)
	wantProvider := strings.ToLower(strings.TrimSpace(req.Provider))
	wantModel := strings.TrimSpace(req.Model)

	out := make([]scoredCandidate, 0, len(raw))
	for _, a := range raw {
		if !IsOAuthAuthType(a.AuthType) || !CanAccess(caller, a) {
			continue
		}
		if a.Paused || a.ReauthRequired {
			continue
		}
		if req.ExcludeIDs != nil && req.ExcludeIDs[a.ID] {
			continue
		}
		if pinned := strings.TrimSpace(req.AccountID); pinned != "" && a.ID != pinned {
			continue
		}
		if wantProvider != "" && !strings.EqualFold(a.Provider, wantProvider) {
			continue
		}
		if wantModel != "" && !accountSupportsModel(a, wantModel) {
			continue
		}
		if m.quota.IsResting(a.ID, accountModelKey(a, wantModel)) || m.quota.IsCapped(a) {
			continue
		}
		if req.Allowed != nil {
			mat, err := m.vault.Decrypt(a.WorkspaceID, a.ID, a.Ciphertext)
			if err != nil || !req.Allowed(&SelectedAccount{Account: a, Credentials: mat}) {
				continue
			}
		}
		snap := m.quota.Snapshot(a)
		out = append(out, scoredCandidate{acct: a, headroom: snap.HeadroomPct, modelRests: m.quota.anyModelRests(a.ID)})
	}
	return out
}

func (m *Manager) stickySessionCountsLocked(now time.Time) map[string]int {
	counts := make(map[string]int)
	for _, e := range m.sticky {
		if now.Before(e.expiresAt) {
			counts[e.accountID]++
		}
	}
	return counts
}

func (m *Manager) pickCandidateWithAffinity(
	workspaceID string,
	userID string,
	scopeKey string,
	candidates []scoredCandidate,
	strategy Strategy,
	prefixHash string,
	policy PoolPolicy,
) (scoredCandidate, bool) {
	if strategy == StrategyOAuthFirstAPIFallback {
		softCap := policy.SoftBalanceCapPct
		if softCap <= 0 {
			softCap = 80
		}
		minHeadroom := 100.0 - softCap
		var healthyOAuth, allOAuth, apiKeyCands []scoredCandidate
		for _, c := range candidates {
			if IsOAuthAuthType(c.acct.AuthType) {
				allOAuth = append(allOAuth, c)
				if c.headroom > minHeadroom {
					healthyOAuth = append(healthyOAuth, c)
				}
			} else {
				apiKeyCands = append(apiKeyCands, c)
			}
		}
		if len(healthyOAuth) > 0 {
			return m.pickCandidateWithAffinity(workspaceID, userID, scopeKey, healthyOAuth, StrategyCacheStickyBalanced, prefixHash, policy)
		}
		if len(apiKeyCands) > 0 {
			return m.pickCandidateWithAffinity(workspaceID, userID, scopeKey, apiKeyCands, StrategyCacheStickyBalanced, prefixHash, policy)
		}
		return m.pickCandidateWithAffinity(workspaceID, userID, scopeKey, allOAuth, StrategyCacheStickyBalanced, prefixHash, policy)
	}
	if strategy == StrategyCacheStickyBalanced {
		softCap := policy.SoftBalanceCapPct
		if softCap <= 0 {
			softCap = 80
		}
		ttl := time.Duration(policy.StickyAffinityTTLSec) * time.Second
		if ttl <= 0 {
			ttl = 10 * time.Minute
		}
		minHeadroomForSticky := 100.0 - softCap

		if policy.ManagedPromptCaching && prefixHash != "" {
			now := m.now()
			stickyKey := workspaceID + "|" + userID + "|" + scopeKey + "|" + prefixHash
			m.mu.Lock()
			entry, hasEntry := m.sticky[stickyKey]
			if hasEntry && now.Before(entry.expiresAt) {
				for _, c := range candidates {
					if c.acct.ID == entry.accountID {
						// Preserve sticky affinity while utilization < softCap (headroom > 100 - softCap).
						if c.headroom > minHeadroomForSticky {
							m.sticky[stickyKey] = stickyEntry{
								accountID: c.acct.ID,
								expiresAt: now.Add(ttl),
							}
							m.mu.Unlock()
							return c, true
						}
						break
					}
				}
			}
			// Rebalance / bind new prefix to the least-utilized healthy account
			// (tie-broken by fewest sticky sessions so teammates stay evenly balanced).
			counts := m.stickySessionCountsLocked(now)
			sort.SliceStable(candidates, func(i, j int) bool {
				if candidates[i].headroom != candidates[j].headroom {
					return candidates[i].headroom > candidates[j].headroom
				}
				ci, cj := counts[candidates[i].acct.ID], counts[candidates[j].acct.ID]
				if ci != cj {
					return ci < cj
				}
				if candidates[i].acct.Priority != candidates[j].acct.Priority {
					return candidates[i].acct.Priority < candidates[j].acct.Priority
				}
				return candidates[i].acct.ID < candidates[j].acct.ID
			})
			chosen := candidates[0]
			m.sticky[stickyKey] = stickyEntry{
				accountID: chosen.acct.ID,
				expiresAt: now.Add(ttl),
			}
			// Prune expired sticky entries lazily if table grows large.
			if len(m.sticky) > 2048 {
				for k, v := range m.sticky {
					if !now.Before(v.expiresAt) {
						delete(m.sticky, k)
					}
				}
			}
			m.mu.Unlock()
			return chosen, false
		}
		// No prefix hash or managed prompt caching disabled -> balanced least_utilized
		return m.pickCandidate(candidates, StrategyLeastUtilized, ""), false
	}
	return m.pickCandidate(candidates, strategy, prefixHash), false
}

func (m *Manager) pickCandidate(candidates []scoredCandidate, strategy Strategy, prefixHash string) scoredCandidate {
	if len(candidates) == 1 {
		return candidates[0]
	}
	switch strategy {
	case StrategyRoundRobin:
		// Build weighted ring (cap per-account weight at 16 to keep selection O(1) fast).
		var totalWeight uint64
		for _, c := range candidates {
			w := c.acct.Weight
			if w <= 0 {
				w = 1
			}
			if w > 16 {
				w = 16
			}
			totalWeight += uint64(w)
		}
		idx := (m.rrIndex.Add(1) - 1) % totalWeight
		var acc uint64
		for _, c := range candidates {
			w := c.acct.Weight
			if w <= 0 {
				w = 1
			}
			if w > 16 {
				w = 16
			}
			acc += uint64(w)
			if idx < acc {
				return c
			}
		}
		return candidates[0]

	case StrategyPriorityFallback:
		sort.SliceStable(candidates, func(i, j int) bool {
			if candidates[i].acct.Priority != candidates[j].acct.Priority {
				return candidates[i].acct.Priority < candidates[j].acct.Priority
			}
			if candidates[i].headroom != candidates[j].headroom {
				return candidates[i].headroom > candidates[j].headroom
			}
			return candidates[i].acct.ID < candidates[j].acct.ID
		})
		return candidates[0]

	case StrategyPrefixSticky:
		if strings.TrimSpace(prefixHash) != "" {
			// Rendezvous (HRW) hashing ensures minimal remapping when one account cools down.
			var best scoredCandidate
			var bestScore uint64
			for i, c := range candidates {
				h := fnv.New64a()
				_, _ = h.Write([]byte(prefixHash))
				_, _ = h.Write([]byte{0})
				_, _ = h.Write([]byte(c.acct.ID))
				score := h.Sum64()
				if i == 0 || score > bestScore {
					best = c
					bestScore = score
				}
			}
			return best
		}
		fallthrough

	default: // StrategyLeastUtilized
		sort.SliceStable(candidates, func(i, j int) bool {
			if candidates[i].headroom != candidates[j].headroom {
				return candidates[i].headroom > candidates[j].headroom
			}
			if candidates[i].acct.Priority != candidates[j].acct.Priority {
				return candidates[i].acct.Priority < candidates[j].acct.Priority
			}
			if candidates[i].acct.Weight != candidates[j].acct.Weight {
				return candidates[i].acct.Weight > candidates[j].acct.Weight
			}
			return candidates[i].acct.ID < candidates[j].acct.ID
		})
		// If top accounts have identical headroom and priority, spread via round-robin.
		top := candidates[0]
		tied := 1
		for tied < len(candidates) &&
			candidates[tied].headroom == top.headroom &&
			candidates[tied].acct.Priority == top.acct.Priority {
			tied++
		}
		if tied > 1 {
			pick := (m.rrIndex.Add(1) - 1) % uint64(tied)
			return candidates[pick]
		}
		return top
	}
}

// MarkReauthRequired sets or clears the reauth_required flag on an OAuth account
// so revoked tokens are skipped by Select until re-authenticated or refreshed.
func (m *Manager) MarkReauthRequired(accountID string, required bool) {
	if strings.TrimSpace(accountID) == "" {
		return
	}
	_, _ = m.store.Update(accountID, func(a *Account) error {
		if required && !IsOAuthAuthType(a.AuthType) {
			return nil
		}
		if a.ReauthRequired == required {
			return nil
		}
		a.ReauthRequired = required
		a.UpdatedAt = m.now().UTC()
		return nil
	})
}

func (m *Manager) accountStatus(a *Account) AccountStatus {
	if a.Paused {
		return StatusPaused
	}
	if a.ReauthRequired {
		return StatusReauthRequired
	}
	if m.quota.IsCooling(a.ID) {
		return StatusCooling
	}
	if m.quota.IsCapped(a) {
		return StatusCapped
	}
	if a.TokenExpiresAt != nil && m.now().After(*a.TokenExpiresAt) && IsOAuthAuthType(a.AuthType) {
		return StatusExpired
	}
	return StatusActive
}

// toViewForCaller builds a caller-scoped AccountView that strips owner PII
// (email, chatgpt_account_id, plan_type) for non-owner, non-admin workspace
// members viewing a shared account (F7).
func (m *Manager) toViewForCaller(caller Caller, a *Account) *AccountView {
	v := m.toView(a)
	if v == nil || a == nil {
		return v
	}
	isOwner := caller.UserID != "" && caller.UserID == a.OwnerUserID
	if !caller.IsAdmin && !isOwner {
		v.Email = ""
		v.ChatGPTAccountID = ""
		v.PlanType = ""
	}
	return v
}

func (m *Manager) toView(a *Account) *AccountView {
	snap := m.quota.Snapshot(a)
	m.mu.RLock()
	counts := m.stickySessionCountsLocked(m.now())
	m.mu.RUnlock()
	snap.StickySessions = counts[a.ID]
	return &AccountView{
		ID:                  a.ID,
		WorkspaceID:         a.WorkspaceID,
		OwnerUserID:         a.OwnerUserID,
		Provider:            a.Provider,
		Label:               a.Label,
		AuthType:            a.AuthType,
		Scope:               a.Scope,
		Models:              append([]string(nil), a.Models...),
		UserModels:          append([]string(nil), a.UserModels...),
		DiscoveredModels:    append([]string(nil), a.DiscoveredModels...),
		ExplicitModels:      a.ExplicitModels,
		ModelsVerified:      a.ModelsVerified,
		LastModelsSyncAt:    a.LastModelsSyncAt,
		LastModelsSyncError: a.LastModelsSyncError,
		Priority:            a.Priority,
		Weight:              a.Weight,
		DailyTokenCap:       a.DailyTokenCap,
		MonthlyUSDCap:       a.MonthlyUSDCap,
		Strategy:            a.Strategy,
		Paused:              a.Paused,
		ReauthRequired:      a.ReauthRequired,
		Status:              m.accountStatus(a),
		KeyFingerprint:      a.KeyFingerprint,
		BaseURL:             a.BaseURL,
		OAuthProvider:       a.OAuthProvider,
		OAuthScopes:         append([]string(nil), a.OAuthScopes...),
		TokenExpiresAt:      a.TokenExpiresAt,
		ChatGPTAccountID:    a.ChatGPTAccountID,
		PlanType:            a.PlanType,
		Email:               a.Email,
		Quota:               snap,
		CreatedAt:           a.CreatedAt,
		UpdatedAt:           a.UpdatedAt,
	}
}

const (
	maxModelsPerAccount               = 128
	maxModelIDLength                  = 128
	maxLabelLength                    = 128
	maxProviderLength                 = 64
	maxBaseURLLength                  = 512
	maxSecretLength                   = 8192
	maxClientIDLength                 = 512
	maxOAuthScopes                    = 32
	maxOAuthScopeLength               = 256
	maxOAuthClientConfigsPerWorkspace = 32

	DefaultMaxAccountsPerWorkspace           = 100
	DefaultMaxAccountsGlobal                 = 0
	DefaultMaxUnverifiedAccountsPerWorkspace = 25
	DefaultMaxUnverifiedAccountsPerUser      = 10
	DefaultMaxUnverifiedAccountsGlobal       = 0
)

func validateOAuthScopes(scopes []string) error {
	if len(scopes) > maxOAuthScopes {
		return fmt.Errorf("%w: too many oauth_scopes (max %d)", ErrInvalidInput, maxOAuthScopes)
	}
	for _, sc := range scopes {
		if len(strings.TrimSpace(sc)) > maxOAuthScopeLength {
			return fmt.Errorf("%w: oauth scope exceeds maximum length (%d)", ErrInvalidInput, maxOAuthScopeLength)
		}
	}
	return nil
}

func accountSupportsModel(a *Account, model string) bool {
	return accountModelKey(a, model) != ""
}

// accountModelKey is the entry of a's model list that serves model, in lower
// case and without the provider's prefix, or "" when none does. One model has
// one key however it is asked for, and a caller cannot make up new ones.
func accountModelKey(a *Account, model string) string {
	found := ""
	for _, m := range a.Models {
		if m == "*" || !isValidModelID(m) {
			continue
		}
		// Match exact entry (including aggregator-qualified IDs like
		// "anthropic/claude-sonnet-5.5" on openrouter) or provider-prefixed form,
		// whichever of the two has the prefix ("openrouter/auto" asked as "auto").
		if strings.EqualFold(m, model) || strings.EqualFold(a.Provider+"/"+m, model) || strings.EqualFold(m, a.Provider+"/"+model) {
			found = m
			break
		}
		// Suffix matching only strips prefixes that map to this account's canonical
		// provider so cross-provider aliases (openrouter/, vercel/, bedrock/,
		// azure/, or arbitrary prefixes) cannot hijack native accounts.
		if prefix, suffix, ok := strings.Cut(model, "/"); ok && found == "" {
			if prefix != "" && canonicalCatalogProvider(prefix) != canonicalCatalogProvider(a.Provider) {
				continue
			}
			if strings.EqualFold(m, suffix) {
				found = m
			}
		}
	}
	found = strings.ToLower(found)
	if prefix, suffix, ok := strings.Cut(found, "/"); ok && strings.EqualFold(prefix, a.Provider) && suffix != "" {
		return suffix
	}
	return found
}

// RestingModel is the model that a 429 with err rests on an account: key, or
// "" (the whole account) when err says that the quota or the credits are used
// up, which no other model of the account escapes.
func RestingModel(key string, err error) string {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr == nil {
		return key
	}
	// A failure rewritten for the client keeps the provider's own words there.
	meta, _ := apiErr.Metadata.(map[string]any)
	providerCode, _ := meta["provider_code"].(string)
	providerType, _ := meta["provider_type"].(string)
	for _, code := range []string{apiErr.Code, apiErr.Type, providerCode, providerType} {
		switch strings.ToLower(code) {
		case "insufficient_quota", "quota_exceeded", "usage_limit_reached", "codex_quota_exceeded":
			return ""
		}
	}
	return key
}

// isValidModelID strictly validates a model identifier: non-empty, <= 128 chars,
// no wildcards ("*"), no whitespace or control characters, safe identifier runes only.
func isValidModelID(id string) bool {
	if len(id) == 0 || len(id) > maxModelIDLength {
		return false
	}
	for i := 0; i < len(id); i++ {
		c := id[i]
		isAlphaNum := (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')
		isPunct := c == '-' || c == '_' || c == '.' || c == '/' || c == ':' || c == '@' || c == '+'
		if !isAlphaNum && !isPunct {
			return false
		}
		if i == 0 && !isAlphaNum {
			return false
		}
	}
	return true
}

var (
	providerCatalogOnce sync.Once
	providerCatalogIdx  map[string]map[string]struct{}
)

func canonicalCatalogProvider(raw string) string {
	s := strings.ToLower(strings.TrimSpace(raw))
	switch s {
	case "openai", "openai-codex", "openai-oidc", "codex", "chatgpt":
		return "openai"
	case "google", "google-oauth", "gemini", "vertex", "vertex_ai", "vertex_ai-language-models", "vertex_ai-chat-models", "palm":
		return "google"
	case "anthropic", "anthropic-oauth", "claude", "claude-oauth", "claude-pro", "claude-max":
		return "anthropic"
	case "xai", "x-ai", "xai-oauth", "grok":
		return "xai"
	case "kimi", "kimi-oauth", "moonshot":
		return "kimi"
	case "meta", "meta-oauth", "llama", "meta_llama":
		return "meta"
	case "deepseek":
		return "deepseek"
	case "mistral", "mistralai":
		return "mistral"
	case "groq":
		return "groq"
	case "qwen", "qwen-oauth", "dashscope", "alibaba":
		return "qwen"
	case "openrouter", "openrouter-oauth":
		return "openrouter"
	case "github-models", "github", "github_copilot":
		return "github-models"
	case "azure", "azure-entra", "azure_ai", "azure_text":
		return "azure"
	case "bedrock", "bedrock_converse", "aws":
		return "bedrock"
	case "custom", "custom-oidc":
		return "custom"
	case "devin", "devin-oauth", "cognition":
		return "devin"
	default:
		return s
	}
}

func buildProviderModelCatalog() map[string]map[string]struct{} {
	providerCatalogOnce.Do(func() {
		idx := make(map[string]map[string]struct{})
		add := func(prov, modelID string) {
			p := canonicalCatalogProvider(prov)
			m := strings.ToLower(strings.TrimSpace(modelID))
			if p == "" || m == "" {
				return
			}
			if idx[p] == nil {
				idx[p] = make(map[string]struct{})
			}
			idx[p][m] = struct{}{}
			if prefix, suffix, ok := strings.Cut(m, "/"); ok && suffix != "" {
				if canonicalCatalogProvider(prefix) == p {
					idx[p][suffix] = struct{}{}
				}
			}
		}
		for _, entry := range OfficialProviderCatalog() {
			for _, m := range entry.Models {
				add(entry.ID, m)
			}
			for _, m := range DefaultModelsForProvider(entry.ID) {
				add(entry.ID, m)
			}
		}
		for _, m := range codexFallbackModels() {
			add("openai", m)
		}
		for _, m := range DefaultModelsForProvider("anthropic") {
			add("anthropic", m)
		}
		for id, info := range modeldb.BundledModels {
			if info == nil {
				continue
			}
			prov := info.Provider
			if prov == "" {
				if prefix, _, ok := strings.Cut(id, "/"); ok {
					prov = prefix
				}
			}
			add(prov, id)
			if info.ID != "" {
				add(prov, info.ID)
			}
			// Aggregators can serve bundled frontier/catalog models with provider prefixes.
			canon := canonicalCatalogProvider(prov)
			if canon == "openai" {
				add("azure", id)
				if info.ID != "" {
					add("azure", info.ID)
				}
			}
			if canon != "" && canon != "custom" {
				add("openrouter", id)
				if info.ID != "" && !strings.Contains(info.ID, "/") {
					add("openrouter", canon+"/"+info.ID)
				}
			}
		}
		providerCatalogIdx = idx
	})
	return providerCatalogIdx
}

func modelInProviderCatalog(provider, oauthProvider, modelID string) bool {
	canon := canonicalCatalogProvider(provider)
	if canon == "" {
		canon = canonicalCatalogProvider(oauthProvider)
	}
	// Custom OIDC endpoints have user-defined model identifiers.
	if canon == "" || canon == "custom" {
		return true
	}
	cat := buildProviderModelCatalog()[canon]
	if len(cat) == 0 {
		return false
	}
	m := strings.ToLower(strings.TrimSpace(modelID))
	if _, ok := cat[m]; ok {
		return true
	}
	if prefix, suffix, ok := strings.Cut(m, "/"); ok && suffix != "" {
		if canonicalCatalogProvider(prefix) == canon {
			if _, ok := cat[suffix]; ok {
				return true
			}
		}
	}
	return false
}

func validateModelsForProvider(provider, oauthProvider string, models []string) ([]string, error) {
	validated, err := validateModels(models)
	if err != nil {
		return nil, err
	}
	canon := canonicalCatalogProvider(provider)
	if canon == "" {
		canon = canonicalCatalogProvider(oauthProvider)
	}
	for _, m := range validated {
		if !modelInProviderCatalog(provider, oauthProvider, m) {
			return nil, fmt.Errorf("%w: model %q is not in the %s provider catalog", ErrInvalidInput, m, canon)
		}
	}
	return validated, nil
}

func validateModels(models []string) ([]string, error) {
	if len(models) == 0 {
		return nil, fmt.Errorf("%w: models must not be empty", ErrInvalidInput)
	}
	if len(models) > maxModelsPerAccount {
		return nil, fmt.Errorf("%w: too many models (max %d)", ErrInvalidInput, maxModelsPerAccount)
	}
	seen := make(map[string]bool, len(models))
	out := make([]string, 0, len(models))
	for _, m := range models {
		t := strings.TrimSpace(m)
		if t == "" || strings.Contains(t, "*") || !isValidModelID(t) {
			return nil, fmt.Errorf("%w: invalid model id %q", ErrInvalidInput, t)
		}
		if seen[t] {
			continue
		}
		seen[t] = true
		out = append(out, t)
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("%w: models must not be empty", ErrInvalidInput)
	}
	return out, nil
}

func sanitizeModels(models []string) []string {
	seen := make(map[string]bool, len(models))
	out := make([]string, 0, len(models))
	for _, m := range models {
		t := strings.TrimSpace(m)
		if !isValidModelID(t) || seen[t] {
			continue
		}
		seen[t] = true
		out = append(out, t)
	}
	return out
}

func normalizeModels(models []string) []string {
	seen := make(map[string]bool, len(models))
	out := make([]string, 0, len(models))
	for _, m := range models {
		t := strings.TrimSpace(m)
		if t == "" || seen[t] {
			continue
		}
		seen[t] = true
		out = append(out, t)
	}
	return out
}

func newAccountID() string {
	var buf [12]byte
	_, _ = rand.Read(buf[:])
	return "pool_" + hex.EncodeToString(buf[:])
}

// IsNotFound reports whether err wraps ErrNotFound.
func IsNotFound(err error) bool { return errors.Is(err, ErrNotFound) }
