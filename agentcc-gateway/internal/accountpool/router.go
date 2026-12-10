package accountpool

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"hash/fnv"
	"io"
	"log/slog"
	"net/http"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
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
	// AccountID, when set, pins selection to that one account. It is applied
	// after CanAccess, so a caller can never reach an account it cannot see.
	AccountID string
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

type storedOAuthClientConfig struct {
	Provider        string
	ClientID        string
	HasClientSecret bool
	Ciphertext      string // AES-256-GCM encrypted CredentialMaterial holding ClientSecret
	RedirectURI     string
	AuthURL         string
	TokenURL        string
	Scopes          []string
	UpdatedAt       time.Time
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

	createMu                sync.Mutex
	maxAccountsPerWorkspace int
	maxAccountsGlobal       int

	mu                  sync.RWMutex
	wsSelections        map[string]int64
	wsFailovers         map[string]int64
	defaultStrategy     map[string]Strategy // workspaceID -> default strategy
	policies            map[string]PoolPolicy
	sticky              map[string]stickyEntry // ws|user|scopeKey|prefixHash -> stickyEntry
	oauthClientConfigs    map[string]map[string]storedOAuthClientConfig // ws -> providerID -> config
	wsLastModelsRefreshAt map[string]time.Time                          // ws -> last actual model refresh timestamp
	refreshClient         *http.Client
	onAccountChanged    func(workspaceID, accountID string)
	stopOnce            sync.Once
	stopCh              chan struct{}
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
	if quota == nil {
		quota = NewQuotaTracker()
	}
	return &Manager{
		vault:                   vault,
		store:                   store,
		oauth:                   oauth,
		quota:                   quota,
		now:                     time.Now,
		maxAccountsPerWorkspace: DefaultMaxAccountsPerWorkspace,
		maxAccountsGlobal:       DefaultMaxAccountsGlobal,
		wsSelections:            make(map[string]int64),
		wsFailovers:             make(map[string]int64),
		defaultStrategy:         make(map[string]Strategy),
		policies:                make(map[string]PoolPolicy),
		sticky:                  make(map[string]stickyEntry),
		oauthClientConfigs:      make(map[string]map[string]storedOAuthClientConfig),
		wsLastModelsRefreshAt:   make(map[string]time.Time),
		refreshClient:           newSSRFSafeHTTPClient(3 * time.Second),
		stopCh:                  make(chan struct{}),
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

func (m *Manager) storeCount(workspaceID string) int {
	type counter interface {
		Count(workspaceID string) int
	}
	if c, ok := m.store.(counter); ok {
		return c.Count(workspaceID)
	}
	return len(m.store.List(workspaceID))
}

func (m *Manager) putAccountWithLimits(acct *Account) error {
	m.createMu.Lock()
	defer m.createMu.Unlock()
	if m.maxAccountsGlobal > 0 && m.storeCount("") >= m.maxAccountsGlobal {
		return fmt.Errorf("%w: global connected account limit reached (%d)", ErrQuotaExceeded, m.maxAccountsGlobal)
	}
	if m.maxAccountsPerWorkspace > 0 && m.storeCount(acct.WorkspaceID) >= m.maxAccountsPerWorkspace {
		return fmt.Errorf("%w: workspace connected account limit reached (%d)", ErrQuotaExceeded, m.maxAccountsPerWorkspace)
	}
	return m.store.Put(acct)
}

// Stop shuts down background tickers started by the Manager.
func (m *Manager) Stop() {
	if m == nil || m.stopCh == nil {
		return
	}
	m.stopOnce.Do(func() {
		close(m.stopCh)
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

// GetPolicy returns the workspace's active balancing & managed prompt-cache policy.
func (m *Manager) GetPolicy(workspaceID string) PoolPolicy {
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
	p, ok := m.policies[caller.WorkspaceID]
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
		m.defaultStrategy[caller.WorkspaceID] = st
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
	m.policies[caller.WorkspaceID] = p
	return p, nil
}

// HasMatchingAccount reports whether caller has at least one active pooled account
// matching model (even if currently rate-limited / cooled down / exhausted).
func (m *Manager) HasMatchingAccount(caller Caller, model string) bool {
	wantModel := strings.TrimSpace(model)
	if !caller.Valid() || wantModel == "" {
		return false
	}
	for _, a := range m.store.List(caller.WorkspaceID) {
		if a == nil || a.Paused || !CanAccess(caller, a) {
			continue
		}
		if accountSupportsModel(a, wantModel) {
			return true
		}
	}
	return false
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
	authType, err := NormalizeAuthType(req.AuthType)
	if err != nil {
		return nil, fmt.Errorf("%w: invalid auth_type", ErrInvalidInput)
	}
	scope, err := NormalizeScope(req.Scope)
	if err != nil {
		return nil, fmt.Errorf("%w: invalid scope", ErrInvalidInput)
	}
	if scope == ScopeWorkspacePool && !caller.IsAdmin {
		return nil, ErrForbidden
	}
	if scope == ScopePersonal && strings.TrimSpace(caller.UserID) == "" {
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
			oauthProv = NormalizeOAuthProviderID(provider)
		}
		if spec, ok := BuiltinOAuthProviders()[oauthProv]; ok {
			tokenURL = spec.TokenURL
		}
	}

	mat := CredentialMaterial{
		APIKey:       strings.TrimSpace(req.APIKey),
		AccessToken:  accessToken,
		RefreshToken: refreshToken,
		ExpiresAt:    req.TokenExpiresAt,
		TokenURL:     tokenURL,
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
	if mat.ActiveSecret() == "" {
		return nil, fmt.Errorf("%w: api_key or oauth_access_token is required", ErrInvalidInput)
	}
	if len(mat.APIKey) > maxSecretLength || len(mat.AccessToken) > maxSecretLength || len(mat.RefreshToken) > maxSecretLength {
		return nil, fmt.Errorf("%w: credential exceeds maximum allowed length (%d)", ErrInvalidInput, maxSecretLength)
	}
	baseURL := strings.TrimSpace(req.BaseURL)
	if len(baseURL) > maxBaseURLLength {
		return nil, fmt.Errorf("%w: base_url exceeds maximum length (%d)", ErrInvalidInput, maxBaseURLLength)
	}
	if baseURL != "" {
		if IsOAuthAuthType(authType) {
			return nil, fmt.Errorf("%w: base_url override is not allowed for OAuth accounts", ErrInvalidInput)
		}
		if !IsAllowedProviderBaseURL(provider, authType, oauthProv, baseURL) {
			return nil, fmt.Errorf("%w: base_url must use https and an allowed official host for provider %s", ErrInvalidInput, provider)
		}
	}

	var modelsList []string
	if len(req.Models) > 0 {
		modelsList, err = validateModels(req.Models)
		if err != nil {
			return nil, err
		}
	} else if IsOAuthAuthType(authType) && NormalizeOAuthProviderID(oauthProv) == "openai-codex" {
		modelsList = DefaultCodexModels()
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

	now := m.now()
	acct := &Account{
		ID:             id,
		WorkspaceID:    caller.WorkspaceID,
		OwnerUserID:    caller.UserID,
		Provider:       provider,
		Label:          label,
		AuthType:       authType,
		Scope:          scope,
		Models:         modelsList,
		Priority:       req.Priority,
		Weight:         weight,
		DailyTokenCap:  req.DailyTokenCap,
		MonthlyUSDCap:  req.MonthlyUSDCap,
		Strategy:       strategy,
		KeyFingerprint: MaskSecret(mat.ActiveSecret()),
		BaseURL:          baseURL,
		OAuthProvider:    oauthProv,
		OAuthScopes:      append([]string(nil), req.OAuthScopes...),
		TokenExpiresAt:   req.TokenExpiresAt,
		ChatGPTAccountID: mat.ChatGPTAccountID,
		PlanType:         mat.PlanType,
		Email:            mat.Email,
		Ciphertext:       ciphertext,
		CreatedAt:      now,
		UpdatedAt:      now,
	}
	if err := m.putAccountWithLimits(acct); err != nil {
		return nil, err
	}
	m.notifyAccountChanged(acct.WorkspaceID, acct.ID)
	return m.toView(acct), nil
}

// CreateAccountFromOAuth persists an account created from an official OAuth2 PKCE callback.
func (m *Manager) CreateAccountFromOAuth(pending *oauthPendingState, mat CredentialMaterial) (*AccountView, error) {
	if pending == nil {
		return nil, ErrInvalidInput
	}
	modelsList := sanitizeModels(pending.Models)
	if len(modelsList) == 0 {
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
	now := m.now()
	acct := &Account{
		ID:             id,
		WorkspaceID:    pending.WorkspaceID,
		OwnerUserID:    pending.OwnerUserID,
		Provider:       pending.TargetProv,
		Label:          pending.Label,
		AuthType:       AuthTypeOAuth2,
		Scope:          pending.Scope,
		Models:         modelsList,
		Priority:       priority,
		Weight:         weight,
		DailyTokenCap:  pending.DailyTokenCap,
		MonthlyUSDCap:  pending.MonthlyUSDCap,
		Strategy:       pending.Strategy,
		KeyFingerprint:   MaskSecret(mat.ActiveSecret()),
		OAuthProvider:    pending.Provider,
		OAuthScopes:      append([]string(nil), pending.Scopes...),
		TokenExpiresAt:   mat.ExpiresAt,
		ChatGPTAccountID: mat.ChatGPTAccountID,
		PlanType:         mat.PlanType,
		Email:            mat.Email,
		Ciphertext:       ciphertext,
		CreatedAt:      now,
		UpdatedAt:      now,
	}
	if err := m.putAccountWithLimits(acct); err != nil {
		return nil, err
	}
	m.notifyAccountChanged(acct.WorkspaceID, acct.ID)
	return m.toView(acct), nil
}

// ListAccounts returns all accounts accessible to caller (their personal accounts + workspace_pool accounts).
func (m *Manager) ListAccounts(caller Caller) ([]AccountView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	raw := m.store.List(caller.WorkspaceID)
	views := make([]AccountView, 0, len(raw))
	for _, a := range raw {
		if !CanAccess(caller, a) {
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
		if req.Scope != nil {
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
			validated, err := validateModels(req.Models)
			if err != nil {
				return err
			}
			acct.Models = validated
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
			newKey := strings.TrimSpace(*req.APIKey)
			if newKey == "" {
				return fmt.Errorf("%w: api_key cannot be empty", ErrInvalidInput)
			}
			if len(newKey) > maxSecretLength {
				return fmt.Errorf("%w: api_key exceeds maximum length (%d)", ErrInvalidInput, maxSecretLength)
			}
			var mat CredentialMaterial
			if acct.Ciphertext != "" {
				dec, decErr := m.vault.Decrypt(acct.WorkspaceID, acct.ID, acct.Ciphertext)
				if decErr != nil {
					return decErr
				}
				mat = dec
			}
			mat.APIKey = newKey
			ct, encErr := m.vault.Encrypt(acct.WorkspaceID, acct.ID, mat)
			if encErr != nil {
				return encErr
			}
			acct.Ciphertext = ct
			acct.KeyFingerprint = MaskSecret(newKey)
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
	candidates := m.eligibleCandidates(caller, req)
	if len(candidates) == 0 {
		return nil, ErrNoEligibleAccount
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
	chosen, stickyHit := m.pickCandidateWithAffinity(caller.WorkspaceID, caller.UserID, scopeKey, candidates, strategy, prefixHash, policy)
	mat, err := m.vault.Decrypt(chosen.acct.WorkspaceID, chosen.acct.ID, chosen.acct.Ciphertext)
	if err != nil {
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
				cur.UpdatedAt = m.now()
				return nil
			}); updErr != nil {
				return updErr
			}
			m.notifyAccountChanged(wsID, acctID)
			return nil
		})
		if err == nil {
			mat = refreshed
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
	}, nil
}

// RefreshAccountOAuth forces an immediate single-flight OAuth token refresh for an account.
func (m *Manager) RefreshAccountOAuth(ctx context.Context, caller Caller, id string) (*AccountView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	acct, ok := m.store.Get(id)
	if !ok || acct.WorkspaceID != caller.WorkspaceID {
		return nil, ErrNotFound
	}
	if !CanMutate(caller, acct) {
		return nil, ErrForbidden
	}
	if !IsOAuthAuthType(acct.AuthType) {
		return nil, fmt.Errorf("%w: account is not an OAuth account", ErrInvalidInput)
	}
	mat, err := m.vault.Decrypt(acct.WorkspaceID, acct.ID, acct.Ciphertext)
	if err != nil {
		return nil, err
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
	_, err = m.oauth.ForceRefreshTokenLatest(ctx, acct.ID, func() (CredentialMaterial, error) {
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
			cur.UpdatedAt = m.now()
			return nil
		})
		if updErr != nil {
			return updErr
		}
		m.notifyAccountChanged(saved.WorkspaceID, saved.ID)
		updatedAcct = saved
		return nil
	})
	if err != nil {
		return nil, err
	}
	if updatedAcct == nil {
		updatedAcct = acct
	}
	return m.toView(updatedAcct), nil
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
	if redirectURI != "" && !isSafeOAuthURL(redirectURI) {
		return nil, fmt.Errorf("%w: redirect_uri must use https and a public host", ErrInvalidInput)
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
	cfg := storedOAuthClientConfig{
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
		m.oauthClientConfigs[caller.WorkspaceID] = make(map[string]storedOAuthClientConfig)
	}
	if _, exists := m.oauthClientConfigs[caller.WorkspaceID][provKey]; !exists && len(m.oauthClientConfigs[caller.WorkspaceID]) >= maxOAuthClientConfigsPerWorkspace {
		m.mu.Unlock()
		return nil, fmt.Errorf("%w: workspace OAuth client config limit reached (%d)", ErrQuotaExceeded, maxOAuthClientConfigsPerWorkspace)
	}
	// Preserve previously saved client_secret ONLY when the caller omitted it on an update
	// AND client_id, auth_url, and token_url are unchanged (Security P0-2).
	if existing, exists := m.oauthClientConfigs[caller.WorkspaceID][provKey]; exists && !cfg.HasClientSecret && existing.HasClientSecret {
		if existing.ClientID == cfg.ClientID && existing.AuthURL == cfg.AuthURL && existing.TokenURL == cfg.TokenURL {
			cfg.HasClientSecret = existing.HasClientSecret
			cfg.Ciphertext = existing.Ciphertext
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

// ListOAuthClientConfigs returns all configured OAuth app configs for caller's workspace (zero secrets).
func (m *Manager) ListOAuthClientConfigs(caller Caller) ([]OAuthClientConfigView, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	m.mu.RLock()
	wsMap := m.oauthClientConfigs[caller.WorkspaceID]
	out := make([]OAuthClientConfigView, 0, len(wsMap))
	for _, cfg := range wsMap {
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
	m.mu.RUnlock()
	sort.Slice(out, func(i, j int) bool { return out[i].Provider < out[j].Provider })
	return out, nil
}

// StartOAuthAuthorization fills in any saved workspace OAuth app config and starts PKCE authorization.
func (m *Manager) StartOAuthAuthorization(caller Caller, req OAuthStartRequest) (*OAuthStartResponse, error) {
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
		validated, err := validateModels(req.Models)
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

	m.mu.RLock()
	wsCfg, hasCfg := m.oauthClientConfigs[caller.WorkspaceID][provKey]
	m.mu.RUnlock()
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
	return m.oauth.StartAuthorization(caller, req)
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
			m.quota.ObserveResponse(sel.Account.ID, res.StatusCode, res.Headers)
		}
		if res.CacheUsage != nil {
			m.quota.RecordCacheUsage(sel.Account.ID, *res.CacheUsage)
		} else if res.TokensUsed > 0 || res.USDUsed > 0 {
			m.quota.RecordUsage(sel.Account.ID, res.TokensUsed, res.USDUsed)
		}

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
	raw := m.store.List(caller.WorkspaceID)
	type agg struct {
		provider  string
		total     int
		active    int
		cooling   int
		headroom  float64
		scopes    map[Scope]bool
		authTypes map[string]bool
	}
	byModel := make(map[string]*agg)

	for _, a := range raw {
		if !CanAccess(caller, a) || a.Paused {
			continue
		}
		snap := m.quota.Snapshot(a)
		cooling := m.quota.IsCooling(a.ID)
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
			if cooling {
				entry.cooling++
			} else if !capped {
				entry.active++
			}
			if snap.HeadroomPct > entry.headroom {
				entry.headroom = snap.HeadroomPct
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
	stickyCounts := m.stickySessionCountsLocked(m.now())
	m.mu.RUnlock()

	var headroomSum float64
	var headroomCount int
	modelsSeen := make(map[string]bool)

	for _, a := range raw {
		if !CanAccess(caller, a) {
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

// RefreshModels discovers live models from connected providers (with short timeout)
// and merges them with the up-to-date 2026 16-provider official catalog.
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
	liveSynced := 0
	for _, a := range raw {
		// Only refresh and persist models for accounts the caller is authorized to mutate (P1-4).
		if !CanMutate(caller, a) || a.Paused {
			continue
		}
		mat, err := m.vault.Decrypt(a.WorkspaceID, a.ID, a.Ciphertext)
		if err != nil || mat.ActiveSecret() == "" {
			continue
		}
		discovered := sanitizeModels(m.fetchLiveProviderModels(ctx, a, mat.ActiveSecret()))
		if len(discovered) > 0 {
			liveSynced++
			// Use atomic Update so concurrent deletions, pauses, scope changes, or key rotations
			// are never overwritten by a stale snapshot from before the outbound fetch.
			_, _ = m.store.Update(a.ID, func(cur *Account) error {
				if cur.WorkspaceID != caller.WorkspaceID || cur.Paused {
					return ErrNotFound
				}
				merged := sanitizeModels(append(append([]string(nil), cur.Models...), discovered...))
				if len(merged) > maxModelsPerAccount {
					merged = merged[:maxModelsPerAccount]
				}
				cur.Models = merged
				cur.UpdatedAt = m.now()
				return nil
			})
			if entry, ok := byProvider[strings.ToLower(a.Provider)]; ok {
				entry.Models = sanitizeModels(append(entry.Models, discovered...))
			}
		}
	}

	now := m.now()
	m.mu.Lock()
	if m.wsLastModelsRefreshAt == nil {
		m.wsLastModelsRefreshAt = make(map[string]time.Time)
	}
	m.wsLastModelsRefreshAt[caller.WorkspaceID] = now
	m.mu.Unlock()

	pooledModels, _ := m.ListPoolModels(caller)
	catalogModels := make(map[string]bool)
	for _, p := range catalog {
		for _, mid := range p.Models {
			catalogModels[p.ID+"/"+mid] = true
		}
	}

	return &ModelsRefreshResult{
		LastRefreshedAt:   now,
		ModelCount:        len(pooledModels),
		CatalogModelCount: len(catalogModels),
		ProviderCount:     len(catalog),
		LiveSynced:        liveSynced,
		Providers:         catalog,
		Models:            pooledModels,
	}, nil
}

// StartModelRefreshTicker periodically refreshes connected account models and
// sweeps expired OAuth pending states in the background (default 30m model tick,
// 1m pending state sweep). Timestamps are recorded per workspace only when at
// least one connected account in that workspace is actually refreshed.
func (m *Manager) StartModelRefreshTicker(ctx context.Context, interval time.Duration) {
	if interval <= 0 {
		interval = 30 * time.Minute
	}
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

// refreshAllLiveAccounts queries live /models endpoints for active connected
// accounts and stamps wsLastModelsRefreshAt only for workspaces that synced.
func (m *Manager) refreshAllLiveAccounts(ctx context.Context) {
	if m == nil || m.store == nil || m.vault == nil {
		return
	}
	accounts := m.store.List("")
	syncedWorkspaces := make(map[string]bool)
	for _, a := range accounts {
		if a == nil || a.Paused {
			continue
		}
		mat, err := m.vault.Decrypt(a.WorkspaceID, a.ID, a.Ciphertext)
		if err != nil || mat.ActiveSecret() == "" {
			continue
		}
		discovered := sanitizeModels(m.fetchLiveProviderModels(ctx, a, mat.ActiveSecret()))
		if len(discovered) == 0 {
			continue
		}
		_, err = m.store.Update(a.ID, func(cur *Account) error {
			if cur.WorkspaceID != a.WorkspaceID || cur.Paused {
				return ErrNotFound
			}
			merged := sanitizeModels(append(append([]string(nil), cur.Models...), discovered...))
			if len(merged) > maxModelsPerAccount {
				merged = merged[:maxModelsPerAccount]
			}
			cur.Models = merged
			cur.UpdatedAt = m.now()
			return nil
		})
		if err == nil {
			syncedWorkspaces[a.WorkspaceID] = true
		}
	}
	if len(syncedWorkspaces) > 0 {
		now := m.now()
		m.mu.Lock()
		if m.wsLastModelsRefreshAt == nil {
			m.wsLastModelsRefreshAt = make(map[string]time.Time)
		}
		for ws := range syncedWorkspaces {
			m.wsLastModelsRefreshAt[ws] = now
		}
		m.mu.Unlock()
	}
}

func (m *Manager) fetchLiveProviderModels(ctx context.Context, acct *Account, secret string) []string {
	if acct == nil || secret == "" {
		return nil
	}
	if IsCodexOAuthAccount(acct, CredentialMaterial{}) {
		return DefaultCodexModels()
	}
	if m.refreshClient == nil {
		return nil
	}
	prov := strings.ToLower(strings.TrimSpace(acct.Provider))
	base := ""
	if !IsOAuthAuthType(acct.AuthType) {
		base = strings.TrimRight(strings.TrimSpace(acct.BaseURL), "/")
		if base != "" && !IsAllowedProviderBaseURL(acct.Provider, acct.AuthType, acct.OAuthProvider, base) {
			return nil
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
	if base == "" || !isSafeOAuthURL(base) {
		return nil
	}
	endpoint := base + "/models"
	reqCtx, cancel := context.WithTimeout(ctx, 2500*time.Millisecond)
	defer cancel()
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil
	}
	req.Header.Set("Accept", "application/json")
	if prov == "anthropic" {
		req.Header.Set("x-api-key", secret)
		req.Header.Set("anthropic-version", "2023-06-01")
	} else if prov == "google" || prov == "gemini" {
		// Send Gemini credentials in header, never in URL query string (P1-4).
		req.Header.Set("x-goog-api-key", secret)
	} else {
		req.Header.Set("Authorization", "Bearer "+secret)
	}
	resp, err := m.refreshClient.Do(req)
	if err != nil {
		return nil
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 512<<10))
	if err != nil {
		return nil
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
	if err := json.Unmarshal(body, &payload); err != nil {
		return nil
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
	if len(out) > 64 {
		out = out[:64]
	}
	return out
}

type scoredCandidate struct {
	acct     *Account
	headroom float64
}

func (m *Manager) eligibleCandidates(caller Caller, req SelectRequest) []scoredCandidate {
	raw := m.store.List(caller.WorkspaceID)
	wantProvider := strings.ToLower(strings.TrimSpace(req.Provider))
	wantModel := strings.TrimSpace(req.Model)

	out := make([]scoredCandidate, 0, len(raw))
	for _, a := range raw {
		if !CanAccess(caller, a) {
			continue
		}
		if a.Paused {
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
		if m.quota.IsCooling(a.ID) || m.quota.IsCapped(a) {
			continue
		}
		snap := m.quota.Snapshot(a)
		out = append(out, scoredCandidate{acct: a, headroom: snap.HeadroomPct})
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

func (m *Manager) accountStatus(a *Account) AccountStatus {
	if a.Paused {
		return StatusPaused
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
		ID:             a.ID,
		WorkspaceID:    a.WorkspaceID,
		OwnerUserID:    a.OwnerUserID,
		Provider:       a.Provider,
		Label:          a.Label,
		AuthType:       a.AuthType,
		Scope:          a.Scope,
		Models:         append([]string(nil), a.Models...),
		Priority:       a.Priority,
		Weight:         a.Weight,
		DailyTokenCap:  a.DailyTokenCap,
		MonthlyUSDCap:  a.MonthlyUSDCap,
		Strategy:       a.Strategy,
		Paused:         a.Paused,
		Status:         m.accountStatus(a),
		KeyFingerprint: a.KeyFingerprint,
		BaseURL:          a.BaseURL,
		OAuthProvider:    a.OAuthProvider,
		OAuthScopes:      append([]string(nil), a.OAuthScopes...),
		TokenExpiresAt:   a.TokenExpiresAt,
		ChatGPTAccountID: a.ChatGPTAccountID,
		PlanType:         a.PlanType,
		Email:            a.Email,
		Quota:            snap,
		CreatedAt:      a.CreatedAt,
		UpdatedAt:      a.UpdatedAt,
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

	DefaultMaxAccountsPerWorkspace = 100
	DefaultMaxAccountsGlobal       = 10000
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
	if len(a.Models) == 0 {
		return false
	}
	for _, m := range a.Models {
		if m == "*" || !isValidModelID(m) {
			continue
		}
		if strings.EqualFold(m, model) {
			return true
		}
		// Match provider-prefixed form e.g. "openai/gpt-4o" vs "gpt-4o"
		if strings.EqualFold(a.Provider+"/"+m, model) {
			return true
		}
		if _, suffix, ok := strings.Cut(model, "/"); ok && strings.EqualFold(m, suffix) {
			return true
		}
	}
	return false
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
