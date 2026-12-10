package accountpool

import (
	"errors"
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
	StatusActive  AccountStatus = "active"
	StatusPaused  AccountStatus = "paused"
	StatusCooling AccountStatus = "cooling"
	StatusCapped  AccountStatus = "capped"
	StatusExpired AccountStatus = "expired"
)

var (
	ErrUnauthenticated      = errors.New("authentication required")
	ErrForbidden            = errors.New("forbidden: insufficient permissions for account")
	ErrNotFound             = errors.New("account not found")
	ErrInvalidInput         = errors.New("invalid input")
	ErrNoEligibleAccount    = errors.New("no eligible pooled account available")
	ErrVaultTampered        = errors.New("encrypted credential authentication failed")
	ErrUnsupportedProvider    = errors.New("unsupported oauth provider")
	ErrInvalidOAuthState      = errors.New("invalid or expired oauth state")
	ErrOAuthExchangeFailed    = errors.New("oauth token exchange failed")
	ErrVaultMasterKeyRequired = errors.New("GATEWAY_POOL_MASTER_KEY is required in production mode")
	ErrVaultMasterKeyWeak     = errors.New("GATEWAY_POOL_MASTER_KEY must be at least 32 high-entropy bytes in production mode")
	ErrQuotaExceeded            = errors.New("account pool limit exceeded")
	ErrBodyTooLarge             = errors.New("request body exceeds maximum allowed size")
	ErrOAuthClientNotConfigured = errors.New("oauth client_id is not configured for this provider")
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
	ID             string     `json:"id"`
	WorkspaceID    string     `json:"workspace_id"`
	OwnerUserID    string     `json:"owner_user_id"`
	Provider       string     `json:"provider"`
	Label          string     `json:"label"`
	AuthType       AuthType   `json:"auth_type"`
	Scope          Scope      `json:"scope"`
	Models         []string   `json:"models"`
	Priority       int        `json:"priority"`
	Weight         int        `json:"weight"`
	DailyTokenCap  int64      `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap  float64    `json:"monthly_usd_cap,omitempty"`
	Strategy       Strategy   `json:"strategy"`
	Paused         bool       `json:"paused"`
	KeyFingerprint string     `json:"key_fingerprint"`
	BaseURL          string     `json:"base_url,omitempty"`
	OAuthProvider    string     `json:"oauth_provider,omitempty"`
	OAuthScopes      []string   `json:"oauth_scopes,omitempty"`
	TokenExpiresAt   *time.Time `json:"token_expires_at,omitempty"`
	ChatGPTAccountID string     `json:"chatgpt_account_id,omitempty"`
	PlanType         string     `json:"plan_type,omitempty"`
	Email            string     `json:"email,omitempty"`
	Ciphertext       string     `json:"ciphertext"`
	CreatedAt      time.Time  `json:"created_at"`
	UpdatedAt      time.Time  `json:"updated_at"`
}

// QuotaSnapshot captures live rate-limit, spend, prompt-cache, and cooldown telemetry for an account.
type QuotaSnapshot struct {
	RPMRemaining             int64      `json:"rpm_remaining,omitempty"`
	RPMLimit                 int64      `json:"rpm_limit,omitempty"`
	TPMRemaining             int64      `json:"tpm_remaining,omitempty"`
	TPMLimit                 int64      `json:"tpm_limit,omitempty"`
	RPMRemainingPct          float64    `json:"rpm_remaining_pct"`
	TPMRemainingPct          float64    `json:"tpm_remaining_pct"`
	HeadroomPct              float64    `json:"headroom_pct"`
	UtilizationPct           float64    `json:"utilization_pct"`
	DailyTokensUsed          int64      `json:"daily_tokens_used"`
	DailyTokenCap            int64      `json:"daily_token_cap,omitempty"`
	MonthlyUSDUsed           float64    `json:"monthly_usd_used"`
	MonthlyUSDCap            float64    `json:"monthly_usd_cap,omitempty"`
	CacheReadTokens          int64      `json:"cache_read_tokens"`
	CacheWriteTokens         int64      `json:"cache_write_tokens"`
	TotalPromptTokens        int64      `json:"total_prompt_tokens"`
	CacheHitRatePct          float64    `json:"cache_hit_rate_pct"`
	EstimatedCacheSavingsUSD float64    `json:"estimated_cache_savings_usd"`
	StickySessions           int        `json:"sticky_sessions"`
	CooldownUntil            *time.Time `json:"cooldown_until,omitempty"`
	CooldownReason           string     `json:"cooldown_reason,omitempty"`
	ConsecutiveFailures      int        `json:"consecutive_failures"`
	TotalRequests            int64      `json:"total_requests"`
	TotalFailovers           int64      `json:"total_failovers"`
	LastStatusCode           int        `json:"last_status_code,omitempty"`
	LastUpdatedAt            *time.Time `json:"last_updated_at,omitempty"`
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

// ModelsRefreshResult is returned by POST /v1/account-pools/models/refresh.
type ModelsRefreshResult struct {
	LastRefreshedAt   time.Time              `json:"last_refreshed_at"`
	ModelCount        int                    `json:"model_count"`
	CatalogModelCount int                    `json:"catalog_model_count,omitempty"`
	ProviderCount     int                    `json:"provider_count"`
	LiveSynced        int                    `json:"live_synced"`
	Providers         []ProviderCatalogEntry `json:"providers"`
	Models            []PoolModelSummary     `json:"models"`
}

// AccountView is the safe, public API representation of an Account (zero secrets).
type AccountView struct {
	ID             string        `json:"id"`
	WorkspaceID    string        `json:"workspace_id"`
	OwnerUserID    string        `json:"owner_user_id"`
	Provider       string        `json:"provider"`
	Label          string        `json:"label"`
	AuthType       AuthType      `json:"auth_type"`
	Scope          Scope         `json:"scope"`
	Models         []string      `json:"models"`
	Priority       int           `json:"priority"`
	Weight         int           `json:"weight"`
	DailyTokenCap  int64         `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap  float64       `json:"monthly_usd_cap,omitempty"`
	Strategy       Strategy      `json:"strategy"`
	Paused         bool          `json:"paused"`
	Status         AccountStatus `json:"status"`
	KeyFingerprint string        `json:"key_fingerprint"`
	BaseURL          string        `json:"base_url,omitempty"`
	OAuthProvider    string        `json:"oauth_provider,omitempty"`
	OAuthScopes      []string      `json:"oauth_scopes,omitempty"`
	TokenExpiresAt   *time.Time    `json:"token_expires_at,omitempty"`
	ChatGPTAccountID string        `json:"chatgpt_account_id,omitempty"`
	PlanType         string        `json:"plan_type,omitempty"`
	Email            string        `json:"email,omitempty"`
	Quota            QuotaSnapshot `json:"quota"`
	CreatedAt      time.Time     `json:"created_at"`
	UpdatedAt      time.Time     `json:"updated_at"`
}

// PoolModelSummary describes a model available across caller-accessible pools.
type PoolModelSummary struct {
	ID              string   `json:"id"`
	Provider        string   `json:"provider"`
	AccountCount    int      `json:"account_count"`
	ActiveAccounts  int      `json:"active_accounts"`
	CoolingAccounts int      `json:"cooling_accounts"`
	HeadroomPct     float64  `json:"headroom_pct"`
	Scopes          []Scope  `json:"scopes"`
	AuthTypes       []string `json:"auth_types"`
}

// PoolHealthSummary summarizes aggregate pool status for a caller.
type PoolHealthSummary struct {
	WorkspaceID              string     `json:"workspace_id"`
	TotalAccounts            int        `json:"total_accounts"`
	ActiveAccounts           int        `json:"active_accounts"`
	CoolingAccounts          int        `json:"cooling_accounts"`
	PausedAccounts           int        `json:"paused_accounts"`
	CappedAccounts           int        `json:"capped_accounts"`
	PersonalCount            int        `json:"personal_count"`
	WorkspaceCount           int        `json:"workspace_pool_count"`
	HeadroomPct              float64    `json:"headroom_pct"`
	TotalFailovers           int64      `json:"total_failovers"`
	TotalSelections          int64      `json:"total_selections"`
	DefaultStrategy          Strategy   `json:"default_strategy"`
	ManagedPromptCaching     bool       `json:"managed_prompt_caching"`
	SoftBalanceCapPct        float64    `json:"soft_balance_cap_pct"`
	TotalCacheReadTokens     int64      `json:"total_cache_read_tokens"`
	TotalCacheWriteTokens    int64      `json:"total_cache_write_tokens"`
	TotalPromptTokens        int64      `json:"total_prompt_tokens"`
	CacheHitRatePct          float64    `json:"cache_hit_rate_pct"`
	EstimatedCacheSavingsUSD float64    `json:"estimated_cache_savings_usd"`
	TotalStickySessions      int        `json:"total_sticky_sessions"`
	ModelsAvailable          int        `json:"models_available"`
	LastModelsRefreshAt      *time.Time `json:"last_models_refresh_at,omitempty"`
}

// CreateAccountRequest is the payload for POST /v1/account-pools.
type CreateAccountRequest struct {
	Provider          string     `json:"provider"`
	Label             string     `json:"label"`
	AuthType          AuthType   `json:"auth_type"`
	Scope             Scope      `json:"scope"`
	APIKey            string     `json:"api_key,omitempty"`
	AccessToken       string     `json:"access_token,omitempty"`
	RefreshToken      string     `json:"refresh_token,omitempty"`
	OAuthAccessToken  string     `json:"oauth_access_token,omitempty"`
	OAuthRefreshToken string     `json:"oauth_refresh_token,omitempty"`
	TokenExpiresAt    *time.Time `json:"token_expires_at,omitempty"`
	BaseURL           string     `json:"base_url,omitempty"`
	Models            []string   `json:"models,omitempty"`
	Priority          int        `json:"priority,omitempty"`
	Weight            int        `json:"weight,omitempty"`
	DailyTokenCap     int64      `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap     float64    `json:"monthly_usd_cap,omitempty"`
	Strategy          Strategy   `json:"strategy,omitempty"`
	OAuthProvider     string     `json:"oauth_provider,omitempty"`
	OAuthScopes       []string   `json:"oauth_scopes,omitempty"`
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

// NormalizeAuthType validates and defaults auth_type.
func NormalizeAuthType(a AuthType) (AuthType, error) {
	switch AuthType(strings.TrimSpace(string(a))) {
	case "", AuthTypeAPIKey:
		return AuthTypeAPIKey, nil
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

// OfficialProviderCatalog returns the 16 official supported providers and their 2026 frontier models.
func OfficialProviderCatalog() []ProviderCatalogEntry {
	return []ProviderCatalogEntry{
		{
			ID:            "anthropic",
			Name:          "Anthropic",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "anthropic-oauth",
			DefaultBase:   "https://api.anthropic.com/v1",
			Models:        []string{"claude-opus-4-5", "claude-sonnet-4-5", "claude-sonnet-4-20250514", "claude-3-5-haiku-20241022"},
			Category:      "frontier",
		},
		{
			ID:            "openai",
			Name:          "OpenAI / Codex",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "openai-codex",
			DefaultBase:   "https://api.openai.com/v1",
			Models:        []string{"gpt-5.4", "gpt-5.3-codex", "gpt-5.2-codex", "gpt-5.1-codex-max", "gpt-5.1-codex-mini", "gpt-5", "o3", "o4-mini", "gpt-4.1", "gpt-4o", "gpt-4o-mini"},
			Category:      "frontier",
		},
		{
			ID:            "google",
			Name:          "Google Gemini / Vertex AI",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "google-oauth",
			DefaultBase:   "https://generativelanguage.googleapis.com/v1beta",
			Models:        []string{"gemini-2.5-pro", "gemini-2.5-flash", "gemini-3-pro", "gemini-4-pro"},
			Category:      "frontier",
		},
		{
			ID:            "github-models",
			Name:          "GitHub Models",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "github-models",
			DefaultBase:   "https://models.inference.ai.azure.com",
			Models:        []string{"openai/gpt-5", "openai/gpt-4.1", "openai/gpt-4o", "meta/llama-4-maverick"},
			Category:      "developer",
		},
		{
			ID:            "xai",
			Name:          "xAI (Grok)",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "xai-oauth",
			DefaultBase:   "https://api.x.ai/v1",
			Models:        []string{"grok-4", "grok-3", "grok-3-mini"},
			Category:      "frontier",
		},
		{
			ID:            "kimi",
			Name:          "Kimi / Moonshot AI",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "kimi-oauth",
			DefaultBase:   "https://api.moonshot.ai/v1",
			Models:        []string{"kimi-k2", "kimi-k2-thinking", "moonshot-v1-128k"},
			Category:      "frontier",
		},
		{
			ID:            "devin",
			Name:          "Devin / Cognition",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "devin-oauth",
			DefaultBase:   "https://api.devin.ai/v1",
			Models:        []string{"devin-2.0", "cognition-code-1"},
			Category:      "developer",
		},
		{
			ID:            "meta",
			Name:          "Meta Llama",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "meta-oauth",
			DefaultBase:   "https://api.llama.com/v1",
			Models:        []string{"llama-4-maverick", "llama-4-scout", "llama-3.3-70b-instruct"},
			Category:      "open-weights",
		},
		{
			ID:          "deepseek",
			Name:        "DeepSeek",
			AuthModes:   []string{"api_key"},
			DefaultBase: "https://api.deepseek.com/v1",
			Models:      []string{"deepseek-r1", "deepseek-v3", "deepseek-chat", "deepseek-reasoner"},
			Category:    "frontier",
		},
		{
			ID:          "mistral",
			Name:        "Mistral AI",
			AuthModes:   []string{"api_key"},
			DefaultBase: "https://api.mistral.ai/v1",
			Models:      []string{"mistral-large-latest", "codestral-latest", "mistral-medium-latest"},
			Category:    "frontier",
		},
		{
			ID:          "groq",
			Name:        "Groq",
			AuthModes:   []string{"api_key"},
			DefaultBase: "https://api.groq.com/openai/v1",
			Models:      []string{"llama-3.3-70b-versatile", "deepseek-r1-distill-llama-70b", "qwen-qwq-32b"},
			Category:    "inference",
		},
		{
			ID:          "qwen",
			Name:        "Qwen / Alibaba DashScope",
			AuthModes:   []string{"api_key"},
			DefaultBase: "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
			Models:      []string{"qwen3-235b-a22b", "qwen3-coder-plus", "qwen-max"},
			Category:    "open-weights",
		},
		{
			ID:            "openrouter",
			Name:          "OpenRouter",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "openrouter-oauth",
			DefaultBase:   "https://openrouter.ai/api/v1",
			Models:        []string{"openrouter/auto", "anthropic/claude-sonnet-4.5", "openai/gpt-5"},
			Category:      "aggregator",
		},
		{
			ID:            "azure",
			Name:          "Azure OpenAI / Foundry",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "azure-entra",
			DefaultBase:   "https://models.inference.ai.azure.com",
			Models:        []string{"gpt-5", "gpt-4.1", "gpt-4o", "o4-mini"},
			Category:      "cloud",
		},
		{
			ID:          "bedrock",
			Name:        "AWS Bedrock",
			AuthModes:   []string{"api_key"},
			DefaultBase: "https://bedrock-runtime.us-east-1.amazonaws.com",
			Models:      []string{"anthropic.claude-sonnet-4-5-20250929-v1:0", "anthropic.claude-3-5-sonnet-20241022-v2:0", "meta.llama4-maverick-17b-instruct-v1:0"},
			Category:    "cloud",
		},
		{
			ID:            "custom",
			Name:          "Custom OIDC / OpenAI-Compatible",
			AuthModes:     []string{"oauth2", "api_key"},
			OAuthProvider: "custom-oidc",
			Models:        []string{"custom/default"},
			Category:      "custom",
		},
	}
}

// DefaultCodexModels returns the default models available on OpenAI Codex OAuth subscriptions.
func DefaultCodexModels() []string {
	return []string{"gpt-5.4", "gpt-5.3-codex", "gpt-5.2-codex", "gpt-5.1-codex-max", "gpt-5.1-codex-mini", "o3", "o4-mini"}
}

// DefaultModelsForProvider returns sensible default model IDs when a caller omits models.
func DefaultModelsForProvider(provider string) []string {
	switch strings.ToLower(strings.TrimSpace(provider)) {
	case "openai-codex", "codex", "chatgpt":
		return DefaultCodexModels()
	case "openai", "openai-oidc":
		return []string{"gpt-5", "o3", "o4-mini", "gpt-4.1", "gpt-4o", "gpt-4o-mini"}
	case "anthropic":
		return []string{"claude-opus-4-5", "claude-sonnet-4-5", "claude-sonnet-4-20250514", "claude-3-5-haiku-20241022"}
	case "google", "gemini", "google-oauth", "vertex":
		return []string{"gemini-2.5-pro", "gemini-2.5-flash", "gemini-3-pro", "gemini-4-pro"}
	case "xai", "grok":
		return []string{"grok-4", "grok-3", "grok-3-mini"}
	case "kimi", "moonshot":
		return []string{"kimi-k2", "kimi-k2-thinking", "moonshot-v1-128k"}
	case "meta", "llama":
		return []string{"llama-4-maverick", "llama-4-scout", "llama-3.3-70b-instruct"}
	case "github-models", "github":
		return []string{"openai/gpt-5", "openai/gpt-4.1", "openai/gpt-4o", "meta/llama-4-maverick"}
	case "devin", "cognition":
		return []string{"devin-2.0", "cognition-code-1"}
	case "deepseek":
		return []string{"deepseek-r1", "deepseek-v3", "deepseek-chat", "deepseek-reasoner"}
	case "mistral":
		return []string{"mistral-large-latest", "codestral-latest", "mistral-medium-latest"}
	case "groq":
		return []string{"llama-3.3-70b-versatile", "deepseek-r1-distill-llama-70b", "qwen-qwq-32b"}
	case "qwen", "dashscope", "alibaba":
		return []string{"qwen3-235b-a22b", "qwen3-coder-plus", "qwen-max"}
	case "openrouter", "openrouter-oauth":
		return []string{"openrouter/auto", "anthropic/claude-sonnet-4.5", "openai/gpt-5"}
	case "azure", "azure-entra":
		return []string{"gpt-5", "gpt-4.1", "gpt-4o", "o4-mini"}
	case "bedrock", "aws":
		return []string{"anthropic.claude-sonnet-4-5-20250929-v1:0", "anthropic.claude-3-5-sonnet-20241022-v2:0", "meta.llama4-maverick-17b-instruct-v1:0"}
	case "custom", "custom-oidc":
		return []string{"custom/default"}
	default:
		return nil
	}
}
