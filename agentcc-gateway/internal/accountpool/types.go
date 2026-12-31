package accountpool

import (
	"errors"
	"net/url"
	"os"
	"strings"
	"time"
)

// Scope defines who can use a pooled provider account.
type Scope string

const (
	// ScopePersonal restricts the account strictly to its owner user.
	ScopePersonal Scope = "personal"
	// ScopeWorkspacePool shares the account across authenticated members of the workspace.
	ScopeWorkspacePool Scope = "workspace_pool"
)

// AuthType defines the credential authentication mechanism.
type AuthType string

const (
	AuthTypeAPIKey AuthType = "api_key"
	AuthTypeOAuth2 AuthType = "oauth2"
	AuthTypeOAuth  AuthType = "oauth"
)

// IsOAuthAuthType reports whether authType represents an OAuth / OIDC credential.
func IsOAuthAuthType(a AuthType) bool {
	return a == AuthTypeOAuth2 || a == AuthTypeOAuth
}

// Strategy defines how the pool router selects among eligible accounts.
type Strategy string

const (
	StrategyCacheStickyBalanced   Strategy = "cache_sticky_balanced"
	StrategyOAuthFirstAPIFallback Strategy = "oauth_first_api_fallback"
	StrategyLeastUtilized         Strategy = "least_utilized"
	StrategyRoundRobin            Strategy = "round_robin"
	StrategyPriorityFallback      Strategy = "priority_fallback"
	StrategyPrefixSticky          Strategy = "prefix_sticky"
)

// AccountStatus summarizes an account's current runtime availability.
type AccountStatus string

const (
	StatusActive         AccountStatus = "active"
	StatusPaused         AccountStatus = "paused"
	StatusCooling        AccountStatus = "cooling"
	StatusCapped         AccountStatus = "capped"
	StatusExpired        AccountStatus = "expired"
	StatusReauthRequired AccountStatus = "reauth_required"
)

var (
	ErrUnauthenticated           = errors.New("authentication required")
	ErrForbidden                 = errors.New("forbidden: insufficient permissions for account")
	ErrNotFound                  = errors.New("account not found")
	ErrInvalidInput              = errors.New("invalid input")
	ErrNoEligibleAccount         = errors.New("no eligible pooled account available")
	ErrVaultTampered             = errors.New("encrypted credential authentication failed")
	ErrUnsupportedProvider       = errors.New("unsupported oauth provider")
	ErrInvalidOAuthState         = errors.New("invalid or expired oauth state")
	ErrOAuthExchangeFailed       = errors.New("oauth token exchange failed")
	ErrVaultMasterKeyRequired    = errors.New("GATEWAY_POOL_MASTER_KEY is required in production mode")
	ErrVaultMasterKeyWeak        = errors.New("GATEWAY_POOL_MASTER_KEY must be at least 32 high-entropy bytes in production mode")
	ErrQuotaExceeded             = errors.New("account pool limit exceeded")
	ErrBodyTooLarge              = errors.New("request body exceeds maximum allowed size")
	ErrOAuthClientNotConfigured  = errors.New("oauth client_id is not configured for this provider")
	ErrOAuthAuthorizationPending = errors.New("oauth authorization pending")
	ErrOAuthSlowDown             = errors.New("oauth slow down")
	ErrOAuthAccessDenied         = errors.New("oauth access denied")
	ErrOAuthExpiredToken         = errors.New("oauth device code expired")
	ErrOAuthOnly                 = errors.New("connected accounts only supports OAuth subscriptions; manage API keys on Gateway Providers")
	ErrDurableStoreRequired      = errors.New("durable account pool store (Redis or GATEWAY_POOL_STORE_PATH) is required in hosted/cloud mode")
	ErrStoreUnavailable          = errors.New("account pool store file cannot be written")
)

// Caller identifies the authenticated principal invoking the account pool API or router.
type Caller struct {
	WorkspaceID string
	UserID      string
	KeyID       string
	IsAdmin     bool
}

// Valid reports whether the caller carries an authenticated workspace identity.
func (c Caller) Valid() bool {
	return strings.TrimSpace(c.WorkspaceID) != ""
}

// CredentialMaterial holds sensitive secrets encrypted at rest by Vault.
// It must NEVER be serialized directly into HTTP responses or logs.
type CredentialMaterial struct {
	APIKey           string            `json:"api_key,omitempty"`
	AccessToken      string            `json:"access_token,omitempty"`
	RefreshToken     string            `json:"refresh_token,omitempty"`
	TokenType        string            `json:"token_type,omitempty"`
	IDToken          string            `json:"id_token,omitempty"`
	ExpiresAt        *time.Time        `json:"expires_at,omitempty"`
	ClientID         string            `json:"client_id,omitempty"`
	ClientSecret     string            `json:"client_secret,omitempty"`
	TokenURL         string            `json:"token_url,omitempty"`
	ResourceURL      string            `json:"resource_url,omitempty"`
	ChatGPTAccountID string            `json:"chatgpt_account_id,omitempty"`
	PlanType         string            `json:"plan_type,omitempty"`
	Email            string            `json:"email,omitempty"`
	ExtraHeaders     map[string]string `json:"extra_headers,omitempty"`
}

// ActiveSecret returns the usable bearer/API credential for upstream calls.
func (m CredentialMaterial) ActiveSecret() string {
	if m.AccessToken != "" {
		return m.AccessToken
	}
	return m.APIKey
}

// Account is the persisted representation of a pooled provider account.
// Secret material is stored ONLY in Ciphertext (AES-256-GCM with AAD).
type Account struct {
	ID                  string     `json:"id"`
	WorkspaceID         string     `json:"workspace_id"`
	OwnerUserID         string     `json:"owner_user_id"`
	Provider            string     `json:"provider"`
	Label               string     `json:"label"`
	AuthType            AuthType   `json:"auth_type"`
	Scope               Scope      `json:"scope"`
	Models              []string   `json:"models"`
	UserModels          []string   `json:"user_models,omitempty"`
	DiscoveredModels    []string   `json:"discovered_models,omitempty"`
	Priority            int        `json:"priority"`
	Weight              int        `json:"weight"`
	DailyTokenCap       int64      `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap       float64    `json:"monthly_usd_cap,omitempty"`
	Strategy            Strategy   `json:"strategy"`
	Paused              bool       `json:"paused"`
	ReauthRequired      bool       `json:"reauth_required,omitempty"`
	KeyFingerprint      string     `json:"key_fingerprint"`
	BaseURL             string     `json:"base_url,omitempty"`
	OAuthProvider       string     `json:"oauth_provider,omitempty"`
	OAuthScopes         []string   `json:"oauth_scopes,omitempty"`
	TokenExpiresAt      *time.Time `json:"token_expires_at,omitempty"`
	ChatGPTAccountID    string     `json:"chatgpt_account_id,omitempty"`
	PlanType            string     `json:"plan_type,omitempty"`
	Email               string     `json:"email,omitempty"`
	ExplicitModels      bool       `json:"explicit_models,omitempty"`
	ModelsVerified      bool       `json:"models_verified"`
	LastModelsSyncAt    *time.Time `json:"last_models_sync_at,omitempty"`
	LastModelsSyncError string     `json:"last_models_sync_error,omitempty"`
	ModelsFiltered      int        `json:"models_filtered,omitempty"`  // listed by the provider, but not for chat
	ModelsTruncated     bool       `json:"models_truncated,omitempty"` // the provider lists more than are kept
	LastModelsAttemptAt *time.Time `json:"last_models_attempt_at,omitempty"`
	ModelsSyncFailures  int        `json:"models_sync_failures,omitempty"`   // in a row
	NextModelsAttemptAt *time.Time `json:"next_models_attempt_at,omitempty"` // set when it is not the usual interval
	ModelsDropSeen      bool       `json:"models_drop_seen,omitempty"`       // the last read had less than half of the models
	ModelsMirrorPending bool       `json:"models_mirror_pending,omitempty"`  // the control plane has not confirmed DiscoveredModels
	UserModelsChecked   bool       `json:"user_models_checked,omitempty"`    // UserModels are a person's choice (dropSavedDefaults)
	Ciphertext          string     `json:"ciphertext"`
	CreatedAt           time.Time  `json:"created_at"`
	UpdatedAt           time.Time  `json:"updated_at"`
}

// QuotaSnapshot captures live rate-limit, spend, prompt-cache, and cooldown telemetry for an account.
type QuotaWindow struct {
	Name          string     `json:"name"`
	UsedPct       float64    `json:"used_pct,omitempty"`
	RemainingPct  float64    `json:"remaining_pct,omitempty"`
	Status        string     `json:"status,omitempty"`
	ResetsAt      *time.Time `json:"resets_at,omitempty"`
	Label         string     `json:"label,omitempty"`
	WindowSeconds int64      `json:"window_seconds,omitempty"`
	ResetAfterSec int64      `json:"reset_after_seconds,omitempty"`
	LimitName     string     `json:"limit_name,omitempty"`
	// UsageUnknown is set when the provider names the window without its usage.
	// UsedPct and RemainingPct say nothing then.
	UsageUnknown bool `json:"usage_unknown,omitempty"`
}
type QuotaSnapshot struct {
	Windows                  []QuotaWindow `json:"windows,omitempty"`
	RPMResetAt               *time.Time    `json:"rpm_reset_at,omitempty"`
	TPMResetAt               *time.Time    `json:"tpm_reset_at,omitempty"`
	RepresentativeWindow     string        `json:"representative_window,omitempty"`
	PlanType                 string        `json:"plan_type,omitempty"`
	OverageStatus            string        `json:"overage_status,omitempty"`
	UsageSource              string        `json:"usage_source,omitempty"`
	UsageSyncedAt            *time.Time    `json:"usage_synced_at,omitempty"`
	DailyResetAt             *time.Time    `json:"daily_reset_at,omitempty"`
	MonthlyResetAt           *time.Time    `json:"monthly_reset_at,omitempty"`
	RPMRemaining             int64         `json:"rpm_remaining,omitempty"`
	RPMLimit                 int64         `json:"rpm_limit,omitempty"`
	TPMRemaining             int64         `json:"tpm_remaining,omitempty"`
	TPMLimit                 int64         `json:"tpm_limit,omitempty"`
	RPMRemainingPct          float64       `json:"rpm_remaining_pct"`
	TPMRemainingPct          float64       `json:"tpm_remaining_pct"`
	HeadroomPct              float64       `json:"headroom_pct"`
	UtilizationPct           float64       `json:"utilization_pct"`
	DailyTokensUsed          int64         `json:"daily_tokens_used"`
	DailyTokenCap            int64         `json:"daily_token_cap,omitempty"`
	MonthlyUSDUsed           float64       `json:"monthly_usd_used"`
	MonthlyUSDCap            float64       `json:"monthly_usd_cap,omitempty"`
	CacheReadTokens          int64         `json:"cache_read_tokens"`
	CacheWriteTokens         int64         `json:"cache_write_tokens"`
	TotalPromptTokens        int64         `json:"total_prompt_tokens"`
	CacheHitRatePct          float64       `json:"cache_hit_rate_pct"`
	EstimatedCacheSavingsUSD float64       `json:"estimated_cache_savings_usd"`
	StickySessions           int           `json:"sticky_sessions"`
	CooldownUntil            *time.Time    `json:"cooldown_until,omitempty"`
	CooldownReason           string        `json:"cooldown_reason,omitempty"`
	ConsecutiveFailures      int           `json:"consecutive_failures"`
	TotalRequests            int64         `json:"total_requests"`
	TotalFailovers           int64         `json:"total_failovers"`
	LastStatusCode           int           `json:"last_status_code,omitempty"`
	LastUpdatedAt            *time.Time    `json:"last_updated_at,omitempty"`

	// LimitReset says whether a person can reset the account's limits now.
	LimitReset *LimitResetStatus `json:"limit_reset,omitempty"`
}

// CacheUsage captures token and prompt-cache telemetry for a single upstream completion.
type CacheUsage struct {
	PromptTokens     int64   `json:"prompt_tokens"`
	CacheReadTokens  int64   `json:"cache_read_tokens"`
	CacheWriteTokens int64   `json:"cache_write_tokens"`
	TotalTokens      int64   `json:"total_tokens"`
	USDUsed          float64 `json:"usd_used"`
}

// PoolPolicy configures workspace-wide balancing and managed prompt-cache affinity.
type PoolPolicy struct {
	Strategy             Strategy `json:"strategy"`
	ManagedPromptCaching bool     `json:"managed_prompt_caching"`
	SoftBalanceCapPct    float64  `json:"soft_balance_cap_pct"`
	StickyAffinityTTLSec int      `json:"sticky_affinity_ttl_sec"`
	FallbackToBYOK       bool     `json:"fallback_to_byok"`
}

// DefaultPoolPolicy returns the recommended balanced + prompt-cache-aware policy.
func DefaultPoolPolicy() PoolPolicy {
	return PoolPolicy{
		Strategy:             StrategyCacheStickyBalanced,
		ManagedPromptCaching: true,
		SoftBalanceCapPct:    80,
		StickyAffinityTTLSec: 600,
		FallbackToBYOK:       true,
	}
}

// UpdatePolicyRequest is the payload for POST /v1/account-pools/policy.
type UpdatePolicyRequest struct {
	Strategy             *Strategy `json:"strategy,omitempty"`
	ManagedPromptCaching *bool     `json:"managed_prompt_caching,omitempty"`
	SoftBalanceCapPct    *float64  `json:"soft_balance_cap_pct,omitempty"`
	StickyAffinityTTLSec *int      `json:"sticky_affinity_ttl_sec,omitempty"`
	FallbackToBYOK       *bool     `json:"fallback_to_byok,omitempty"`
}

// ProviderCatalogEntry describes one of the 16 official supported providers.
type ProviderCatalogEntry struct {
	ID            string   `json:"id"`
	Name          string   `json:"name"`
	AuthModes     []string `json:"auth_modes"`
	OAuthProvider string   `json:"oauth_provider,omitempty"`
	DefaultBase   string   `json:"default_base_url,omitempty"`
	Models        []string `json:"models"`
	Category      string   `json:"category"`
}

// AccountRefreshError reports a sanitized upstream model-list fetch failure for one account.
type AccountRefreshError struct {
	AccountID string `json:"account_id"`
	Provider  string `json:"provider"`
	Label     string `json:"label,omitempty"`
	Error     string `json:"error"`
}

// ModelsRefreshResult is returned by POST /v1/account-pools/models/refresh.
type ModelsRefreshResult struct {
	LastRefreshedAt        *time.Time             `json:"last_refreshed_at,omitempty"`
	LastAttemptAt          time.Time              `json:"last_attempt_at"`
	ModelCount             int                    `json:"model_count"`
	LiveModelCount         int                    `json:"live_model_count"`
	StaticFallbackCount    int                    `json:"static_fallback_count"`
	CatalogModelCount      int                    `json:"catalog_model_count,omitempty"`
	ProviderCount          int                    `json:"provider_count"`
	ConnectedProviderCount int                    `json:"connected_provider_count"`
	LiveSynced             int                    `json:"live_synced"`
	LiveFailed             int                    `json:"live_failed"`
	Errors                 []AccountRefreshError  `json:"errors,omitempty"`
	Providers              []ProviderCatalogEntry `json:"providers"`
	Models                 []PoolModelSummary     `json:"models"`
}

// AccountView is the safe, public API representation of an Account (zero secrets).
type AccountView struct {
	ID                  string        `json:"id"`
	WorkspaceID         string        `json:"workspace_id"`
	OwnerUserID         string        `json:"owner_user_id"`
	Provider            string        `json:"provider"`
	Label               string        `json:"label"`
	AuthType            AuthType      `json:"auth_type"`
	Scope               Scope         `json:"scope"`
	Models              []string      `json:"models"`
	UserModels          []string      `json:"user_models,omitempty"`
	DiscoveredModels    []string      `json:"discovered_models,omitempty"`
	Priority            int           `json:"priority"`
	Weight              int           `json:"weight"`
	DailyTokenCap       int64         `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap       float64       `json:"monthly_usd_cap,omitempty"`
	Strategy            Strategy      `json:"strategy"`
	Paused              bool          `json:"paused"`
	ReauthRequired      bool          `json:"reauth_required,omitempty"`
	Status              AccountStatus `json:"status"`
	KeyFingerprint      string        `json:"key_fingerprint"`
	BaseURL             string        `json:"base_url,omitempty"`
	OAuthProvider       string        `json:"oauth_provider,omitempty"`
	OAuthScopes         []string      `json:"oauth_scopes,omitempty"`
	TokenExpiresAt      *time.Time    `json:"token_expires_at,omitempty"`
	ChatGPTAccountID    string        `json:"chatgpt_account_id,omitempty"`
	PlanType            string        `json:"plan_type,omitempty"`
	Email               string        `json:"email,omitempty"`
	ExplicitModels      bool          `json:"explicit_models,omitempty"`
	ModelsVerified      bool          `json:"models_verified"`
	LastModelsSyncAt    *time.Time    `json:"last_models_sync_at,omitempty"`
	LastModelsSyncError string        `json:"last_models_sync_error,omitempty"`
	LastModelsAttemptAt *time.Time    `json:"last_models_attempt_at,omitempty"`
	ModelsSyncFailures  int           `json:"models_sync_failures,omitempty"`
	ModelsSync          string        `json:"models_sync,omitempty"` // ok, pending, failed or static
	ModelsFiltered      int           `json:"models_filtered,omitempty"`
	ModelsTruncated     bool          `json:"models_truncated,omitempty"`
	Quota               QuotaSnapshot `json:"quota"`
	CreatedAt           time.Time     `json:"created_at"`
	UpdatedAt           time.Time     `json:"updated_at"`
}

// PoolModelSummary describes a model available across caller-accessible pools.
type PoolModelSummary struct {
	ID              string        `json:"id"`
	Provider        string        `json:"provider"`
	AccountCount    int           `json:"account_count"`
	ActiveAccounts  int           `json:"active_accounts"`
	CoolingAccounts int           `json:"cooling_accounts"`
	HeadroomPct     float64       `json:"headroom_pct"`
	Scopes          []Scope       `json:"scopes"`
	AuthTypes       []string      `json:"auth_types"`
	Quota           QuotaSnapshot `json:"quota"`
}

// PoolHealthSummary summarizes aggregate pool status for a caller.
type PoolHealthSummary struct {
	WorkspaceID                string     `json:"workspace_id"`
	TotalAccounts              int        `json:"total_accounts"`
	ActiveAccounts             int        `json:"active_accounts"`
	CoolingAccounts            int        `json:"cooling_accounts"`
	PausedAccounts             int        `json:"paused_accounts"`
	CappedAccounts             int        `json:"capped_accounts"`
	PersonalCount              int        `json:"personal_count"`
	WorkspaceCount             int        `json:"workspace_pool_count"`
	HeadroomPct                float64    `json:"headroom_pct"`
	TotalFailovers             int64      `json:"total_failovers"`
	TotalSelections            int64      `json:"total_selections"`
	DefaultStrategy            Strategy   `json:"default_strategy"`
	ManagedPromptCaching       bool       `json:"managed_prompt_caching"`
	SoftBalanceCapPct          float64    `json:"soft_balance_cap_pct"`
	TotalCacheReadTokens       int64      `json:"total_cache_read_tokens"`
	TotalCacheWriteTokens      int64      `json:"total_cache_write_tokens"`
	TotalPromptTokens          int64      `json:"total_prompt_tokens"`
	CacheHitRatePct            float64    `json:"cache_hit_rate_pct"`
	EstimatedCacheSavingsUSD   float64    `json:"estimated_cache_savings_usd"`
	TotalStickySessions        int        `json:"total_sticky_sessions"`
	ModelsAvailable            int        `json:"models_available"`
	LastModelsRefreshAt        *time.Time `json:"last_models_refresh_at,omitempty"`
	LastModelsRefreshAttemptAt *time.Time `json:"last_models_refresh_attempt_at,omitempty"`
	LastModelsRefreshError     string     `json:"last_models_refresh_error,omitempty"`
}

// CreateAccountRequest is the payload for POST /v1/account-pools.
type CreateAccountRequest struct {
	Provider          string              `json:"provider"`
	Label             string              `json:"label"`
	AuthType          AuthType            `json:"auth_type"`
	Scope             Scope               `json:"scope"`
	OwnerUserID       string              `json:"owner_user_id,omitempty"`
	APIKey            string              `json:"api_key,omitempty"`
	AccessToken       string              `json:"access_token,omitempty"`
	RefreshToken      string              `json:"refresh_token,omitempty"`
	OAuthAccessToken  string              `json:"oauth_access_token,omitempty"`
	OAuthRefreshToken string              `json:"oauth_refresh_token,omitempty"`
	TokenExpiresAt    *time.Time          `json:"token_expires_at,omitempty"`
	BaseURL           string              `json:"base_url,omitempty"`
	Models            []string            `json:"models,omitempty"`
	Priority          int                 `json:"priority,omitempty"`
	Weight            int                 `json:"weight,omitempty"`
	DailyTokenCap     int64               `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap     float64             `json:"monthly_usd_cap,omitempty"`
	Strategy          Strategy            `json:"strategy,omitempty"`
	OAuthProvider     string              `json:"oauth_provider,omitempty"`
	Credentials       *CredentialMaterial `json:"credentials,omitempty"`
	OAuthScopes       []string            `json:"oauth_scopes,omitempty"`
}

// OAuthClientConfigRequest configures a workspace's OAuth2 app credentials for a provider.
type OAuthClientConfigRequest struct {
	Provider     string   `json:"provider"`
	ClientID     string   `json:"client_id"`
	ClientSecret string   `json:"client_secret,omitempty"`
	RedirectURI  string   `json:"redirect_uri,omitempty"`
	AuthURL      string   `json:"auth_url,omitempty"`
	TokenURL     string   `json:"token_url,omitempty"`
	Scopes       []string `json:"scopes,omitempty"`
}

// OAuthClientConfigView is the safe public view of a workspace's OAuth app config (zero secrets).
type OAuthClientConfigView struct {
	Provider        string    `json:"provider"`
	ClientID        string    `json:"client_id"`
	HasClientSecret bool      `json:"has_client_secret"`
	RedirectURI     string    `json:"redirect_uri,omitempty"`
	AuthURL         string    `json:"auth_url,omitempty"`
	TokenURL        string    `json:"token_url,omitempty"`
	Scopes          []string  `json:"scopes,omitempty"`
	Configured      bool      `json:"configured"`
	UpdatedAt       time.Time `json:"updated_at"`
}

// UpdateAccountRequest is the payload for PATCH /v1/account-pools/{id}.
type UpdateAccountRequest struct {
	Label         *string   `json:"label,omitempty"`
	Scope         *Scope    `json:"scope,omitempty"`
	Paused        *bool     `json:"paused,omitempty"`
	Models        []string  `json:"models,omitempty"`
	Priority      *int      `json:"priority,omitempty"`
	Weight        *int      `json:"weight,omitempty"`
	DailyTokenCap *int64    `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap *float64  `json:"monthly_usd_cap,omitempty"`
	Strategy      *Strategy `json:"strategy,omitempty"`
	APIKey        *string   `json:"api_key,omitempty"`
	BaseURL       *string   `json:"base_url,omitempty"`
}

// NormalizeScope validates and defaults scope.
func NormalizeScope(s Scope) (Scope, error) {
	switch Scope(strings.TrimSpace(string(s))) {
	case "", ScopeWorkspacePool:
		return ScopeWorkspacePool, nil
	case ScopePersonal:
		return ScopePersonal, nil
	default:
		return "", ErrInvalidInput
	}
}

// NormalizeAuthType validates auth_type for Connected Accounts (OAuth-only).
// Omitted auth_type and explicit api_key are rejected with ErrOAuthOnly so
// BYOK API keys stay strictly on /dashboard/gateway/providers.
func NormalizeAuthType(a AuthType) (AuthType, error) {
	switch AuthType(strings.ToLower(strings.TrimSpace(string(a)))) {
	case "", AuthTypeAPIKey:
		return "", ErrOAuthOnly
	case AuthTypeOAuth2:
		return AuthTypeOAuth2, nil
	case AuthTypeOAuth:
		return AuthTypeOAuth, nil
	default:
		return "", ErrInvalidInput
	}
}

// NormalizeStrategy validates and defaults strategy.
func NormalizeStrategy(s Strategy) (Strategy, error) {
	switch Strategy(strings.TrimSpace(string(s))) {
	case "", StrategyCacheStickyBalanced:
		return StrategyCacheStickyBalanced, nil
	case StrategyOAuthFirstAPIFallback:
		return StrategyOAuthFirstAPIFallback, nil
	case StrategyLeastUtilized:
		return StrategyLeastUtilized, nil
	case StrategyRoundRobin:
		return StrategyRoundRobin, nil
	case StrategyPriorityFallback:
		return StrategyPriorityFallback, nil
	case StrategyPrefixSticky:
		return StrategyPrefixSticky, nil
	default:
		return "", ErrInvalidInput
	}
}

// OfficialProviderCatalog returns the 16 supported OAuth provider entries with
// suggested default model IDs sourced from the maintained gateway model DB.
// Connected Accounts itself is OAuth-only; live /models discovery replaces
// unverified defaults when an account syncs.
func OfficialProviderCatalog() []ProviderCatalogEntry {
	return []ProviderCatalogEntry{
		{
			ID:            "anthropic",
			Name:          "Anthropic",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "anthropic-oauth",
			DefaultBase:   "https://api.anthropic.com/v1",
			Models:        DefaultModelsForProvider("anthropic"),
			Category:      "frontier",
		},
		{
			ID:            "openai",
			Name:          "OpenAI / Codex",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "openai-codex",
			DefaultBase:   "https://api.openai.com/v1",
			Models:        []string{"gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-5.3-codex", "gpt-5.2-codex", "gpt-4.1", "gpt-4o", "gpt-4o-mini"},
			Category:      "frontier",
		},
		{
			ID:            "google",
			Name:          "Google Gemini / Vertex AI",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "google-oauth",
			DefaultBase:   "https://generativelanguage.googleapis.com/v1beta",
			Models:        []string{"gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-argon", "gemini-3-flash"},
			Category:      "frontier",
		},
		{
			ID:            "github-models",
			Name:          "GitHub Models",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "github-models",
			DefaultBase:   "https://models.inference.ai.azure.com",
			Models:        []string{"openai/gpt-6.2-sol", "openai/gpt-4.1", "openai/gpt-4o", "meta/llama-4-maverick"},
			Category:      "developer",
		},
		{
			ID:            "xai",
			Name:          "xAI (Grok)",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "xai-oauth",
			DefaultBase:   "https://api.x.ai/v1",
			Models:        []string{"grok-4.7", "grok-4.6", "grok-4.5"},
			Category:      "frontier",
		},
		{
			ID:            "kimi",
			Name:          "Kimi / Moonshot AI",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "kimi-oauth",
			DefaultBase:   "https://api.moonshot.ai/v1",
			Models:        []string{"kimi-for-coding", "kimi-k3.1-pro", "moonshot-v1-128k"},
			Category:      "frontier",
		},
		{
			ID:          "deepseek",
			Name:        "DeepSeek",
			AuthModes:   []string{"oauth2"},
			DefaultBase: "https://api.deepseek.com/v1",
			Models:      []string{"deepseek-v4.1-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner"},
			Category:    "frontier",
		},
		{
			ID:          "mistral",
			Name:        "Mistral AI",
			AuthModes:   []string{"oauth2"},
			DefaultBase: "https://api.mistral.ai/v1",
			Models:      []string{"mistral-large-4-0", "mistral-large-latest", "codestral-latest"},
			Category:    "frontier",
		},
		{
			ID:          "groq",
			Name:        "Groq",
			AuthModes:   []string{"oauth2"},
			DefaultBase: "https://api.groq.com/openai/v1",
			Models:      []string{"llama-3.3-70b-versatile", "qwen-qwq-32b"},
			Category:    "inference",
		},
		{
			ID:            "qwen",
			Name:          "Qwen / Alibaba DashScope",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "qwen-oauth",
			DefaultBase:   "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
			Models:        []string{"qwen4-max", "qwen4-35b-a3b", "qwen3.8-flash"},
			Category:      "open-weights",
		},
		{
			ID:            "openrouter",
			Name:          "OpenRouter",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "openrouter-oauth",
			DefaultBase:   "https://openrouter.ai/api/v1",
			Models:        []string{"openrouter/auto", "anthropic/claude-sonnet-5.5", "openai/gpt-6.2-sol"},
			Category:      "aggregator",
		},
		{
			ID:            "azure",
			Name:          "Azure OpenAI / Foundry",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "azure-entra",
			DefaultBase:   "https://models.inference.ai.azure.com",
			Models:        []string{"gpt-6.2-sol", "gpt-4.1", "gpt-4o", "o4-mini"},
			Category:      "cloud",
		},
		{
			ID:          "bedrock",
			Name:        "AWS Bedrock",
			AuthModes:   []string{"oauth2"},
			DefaultBase: "https://bedrock-runtime.us-east-1.amazonaws.com",
			Models:      []string{"anthropic.claude-sonnet-5-5", "anthropic.claude-opus-5-5", "anthropic.claude-sonnet-4-5-20250929-v1:0"},
			Category:    "cloud",
		},
		{
			ID:            "custom",
			Name:          "Custom OIDC / OpenAI-Compatible",
			AuthModes:     []string{"oauth2"},
			OAuthProvider: "custom-oidc",
			Models:        []string{"custom/default"},
			Category:      "custom",
		},
	}
}

// codexFallbackModels returns the models that an OpenAI Codex OAuth subscription is
// given until its own list has been read.
func codexFallbackModels() []string {
	return []string{"gpt-5.3-codex", "gpt-5.2-codex", "gpt-5.4"}
}

// DefaultModelsForProvider returns suggested fallback model IDs when a caller omits models.
// These are marked unverified until a live provider /models discovery succeeds.
func DefaultModelsForProvider(provider string) []string {
	switch strings.ToLower(strings.TrimSpace(provider)) {
	case "openai-codex", "codex", "chatgpt":
		return codexFallbackModels()
	case "openai", "openai-oidc":
		return []string{"gpt-6.2-sol", "gpt-6.1-terra", "gpt-4.1", "gpt-4o", "gpt-4o-mini"}
	case "anthropic":
		return []string{"claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5"}
	case "google", "gemini", "google-oauth", "vertex":
		return []string{"gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-argon", "gemini-3-flash"}
	case "xai", "grok":
		return []string{"grok-4.7", "grok-4.6", "grok-4.5"}
	case "kimi", "moonshot":
		return []string{"kimi-for-coding", "kimi-k3.1-pro", "moonshot-v1-128k"}
	case "meta", "llama":
		return []string{"muse-ember", "muse-wonder-1.0", "llama-4-maverick", "llama-4-scout", "llama-3.3-70b-instruct"}
	case "github-models", "github":
		return []string{"openai/gpt-6.2-sol", "openai/gpt-4.1", "openai/gpt-4o", "meta/llama-4-maverick"}
	case "devin", "cognition":
		return nil
	case "deepseek":
		return []string{"deepseek-v4.1-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner"}
	case "mistral":
		return []string{"mistral-large-4-0", "mistral-large-latest", "codestral-latest"}
	case "groq":
		return []string{"llama-3.3-70b-versatile", "qwen-qwq-32b"}
	case "qwen", "dashscope", "alibaba", "qwen-oauth":
		return []string{"qwen4-max", "qwen4-35b-a3b", "qwen3.8-flash"}
	case "openrouter", "openrouter-oauth":
		return []string{"openrouter/auto", "anthropic/claude-sonnet-5.5", "openai/gpt-6.2-sol"}
	case "azure", "azure-entra":
		return []string{"gpt-6.2-sol", "gpt-4.1", "gpt-4o", "o4-mini"}
	case "bedrock", "aws":
		return []string{"anthropic.claude-sonnet-5-5", "anthropic.claude-opus-5-5", "anthropic.claude-sonnet-4-5-20250929-v1:0"}
	case "custom", "custom-oidc":
		return []string{"custom/default"}
	default:
		return nil
	}
}

// OAuthInferenceConfig describes the upstream endpoint, wire format, auth mode,
// and required headers for inference and model discovery on an OAuth account.
type OAuthInferenceConfig struct {
	BaseURL     string
	APIFormat   string
	Headers     map[string]string
	OAuthBearer bool
}

func xaiClientVersion() string {
	if v := strings.TrimSpace(os.Getenv("AGENTCC_XAI_CLIENT_VERSION")); v != "" {
		return v
	}
	return "1.0.112"
}

func normalizeQwenResourceURL(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	if !strings.Contains(trimmed, "://") {
		trimmed = "https://" + strings.TrimLeft(trimmed, "/")
	}
	if !isAllowedQwenResourceURL(trimmed) {
		return ""
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" {
		return ""
	}
	if !allowInsecureLoopbackForTest.Load() && !strings.EqualFold(u.Scheme, "https") {
		return ""
	}
	if u.Path == "" || u.Path == "/" {
		u.Path = "/v1"
	} else {
		u.Path = strings.TrimRight(u.Path, "/")
	}
	u.RawQuery = ""
	u.Fragment = ""
	return strings.TrimRight(u.String(), "/")
}

// IsGoogleOAuthAccount reports whether acct is a Google / Gemini OAuth account.
func IsGoogleOAuthAccount(acct *Account) bool {
	if acct == nil || !IsOAuthAuthType(acct.AuthType) {
		return false
	}
	return canonicalCatalogProvider(acct.Provider) == "google" || NormalizeOAuthProviderID(acct.OAuthProvider) == "google-oauth"
}

// IsGitHubCopilotOAuthAccount reports whether acct is a GitHub OAuth account
// that authenticates via the Copilot token exchange (with optional GitHub Models fallback).
func IsGitHubCopilotOAuthAccount(acct *Account, _ CredentialMaterial) bool {
	if acct == nil || !IsOAuthAuthType(acct.AuthType) {
		return false
	}
	return canonicalCatalogProvider(acct.Provider) == "github-models" || NormalizeOAuthProviderID(acct.OAuthProvider) == "github-models"
}

// ResolveOAuthInferenceConfig returns the real upstream base URL, API format,
// required headers, and OAuth bearer flag for a Connected Accounts OAuth credential.
func ResolveOAuthInferenceConfig(acct *Account, creds CredentialMaterial) OAuthInferenceConfig {
	prov := ""
	oauthProv := ""
	baseOverride := ""
	if acct != nil {
		prov = canonicalCatalogProvider(acct.Provider)
		oauthProv = NormalizeOAuthProviderID(acct.OAuthProvider)
		baseOverride = strings.TrimRight(strings.TrimSpace(acct.BaseURL), "/")
	}
	if prov == "" && oauthProv != "" {
		if spec, ok := BuiltinOAuthProviders()[oauthProv]; ok {
			prov = canonicalCatalogProvider(spec.TargetProvider)
		}
	}
	if prov == "" && strings.HasPrefix(strings.ToLower(strings.TrimSpace(creds.ActiveSecret())), "sk-ant-oat") {
		prov = "anthropic"
	}

	switch prov {
	case "anthropic":
		return OAuthInferenceConfig{
			BaseURL:     "https://api.anthropic.com",
			APIFormat:   "anthropic",
			OAuthBearer: true,
		}
	case "google":
		return OAuthInferenceConfig{
			BaseURL:     "https://generativelanguage.googleapis.com",
			APIFormat:   "gemini",
			OAuthBearer: true,
		}
	case "openrouter":
		return OAuthInferenceConfig{
			BaseURL:   "https://openrouter.ai/api/v1",
			APIFormat: "openai",
		}
	case "xai":
		ver := xaiClientVersion()
		return OAuthInferenceConfig{
			BaseURL:   "https://cli-chat-proxy.grok.com/v1",
			APIFormat: "openai",
			Headers: map[string]string{
				"x-grok-client-version":    ver,
				"x-grok-client-identifier": "grok-shell",
				"User-Agent":               "xai-grok-workspace/" + ver,
				"x-xai-token-auth":         "xai-grok-cli",
			},
		}
	case "kimi":
		return OAuthInferenceConfig{
			BaseURL:   "https://api.kimi.com/coding/v1",
			APIFormat: "openai",
			Headers: map[string]string{
				"x-msh-platform": "kimi_cli",
				"x-msh-version":  "1.0.0",
				"User-Agent":     "KimiCLI/1.0.0",
			},
		}
	case "qwen":
		baseURL := "https://portal.qwen.ai/v1"
		if resolved := normalizeQwenResourceURL(creds.ResourceURL); resolved != "" {
			baseURL = resolved
		}
		return OAuthInferenceConfig{
			BaseURL:   baseURL,
			APIFormat: "openai",
		}
	case "github-models":
		return OAuthInferenceConfig{
			BaseURL:   "https://models.inference.ai.azure.com",
			APIFormat: "openai",
		}
	case "devin":
		return OAuthInferenceConfig{
			BaseURL:   "https://api.devin.ai/v1",
			APIFormat: "openai",
		}
	case "meta":
		return OAuthInferenceConfig{
			BaseURL:   "https://api.llama.com/v1",
			APIFormat: "openai",
		}
	case "azure":
		baseURL := ""
		if baseOverride != "" && IsAllowedProviderBaseURL("azure", AuthTypeOAuth2, "azure-entra", baseOverride) {
			baseURL = baseOverride
		}
		return OAuthInferenceConfig{
			BaseURL:   baseURL,
			APIFormat: "openai",
		}
	case "custom":
		baseURL := ""
		if baseOverride != "" && isSafeOAuthURL(baseOverride) {
			baseURL = baseOverride
		}
		return OAuthInferenceConfig{
			BaseURL:   baseURL,
			APIFormat: "openai",
		}
	default:
		return OAuthInferenceConfig{
			APIFormat: "openai",
		}
	}
}
