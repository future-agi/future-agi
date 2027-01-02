package accountpool

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	defaultStateTTL      = 10 * time.Minute
	defaultRefreshBuffer = 2 * time.Minute

	// Bounds on in-memory OAuth pending states to prevent cross-tenant heap exhaustion (F5).
	DefaultMaxPendingPerUser      = 10
	DefaultMaxPendingPerWorkspace = 50
	DefaultMaxPendingGlobal       = 2000

	// Official Anthropic Claude public OAuth2 PKCE S256 client defaults.
	DefaultAnthropicOAuthClientID    = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
	AnthropicOAuthAuthURL            = "https://claude.ai/oauth/authorize"
	AnthropicOAuthTokenURL           = "https://platform.claude.com/v1/oauth/token"
	AnthropicOAuthDefaultRedirectURI = "https://console.anthropic.com/oauth/code/callback"
	AnthropicOAuthBetaHeader         = "oauth-2025-04-20"

	// Official OpenAI Codex CLI public OAuth2 PKCE S256 client defaults.
	DefaultOpenAICodexClientID    = "app_EMoamEEZ73f0CkXaXp7hrann"
	OpenAICodexAuthURL            = "https://auth.openai.com/oauth/authorize"
	OpenAICodexTokenURL           = "https://auth.openai.com/oauth/token"
	OpenAICodexDefaultRedirectURI = "http://localhost:1455/auth/callback"

	// Official public OAuth Device Flow client IDs and endpoints (zero client secrets).
	DefaultGitHubOAuthClientID = "Iv1.b507a08c87ecfe98"
	GitHubOAuthDeviceURL       = "https://github.com/login/device/code"
	GitHubOAuthTokenURL        = "https://github.com/login/oauth/access_token"
	GitHubOAuthVerificationURI = "https://github.com/login/device"

	DefaultXAIOAuthClientID = "b1a00492-073a-47ea-816f-4c329264a828"
	XAIOAuthAuthURL         = "https://auth.x.ai/oauth2/authorize"
	XAIOAuthTokenURL        = "https://auth.x.ai/oauth2/token"
	XAIOAuthDeviceURL       = "https://auth.x.ai/oauth2/device/code"
	XAIOAuthVerificationURI = "https://accounts.x.ai/oauth2/device"

	DefaultKimiOAuthClientID = "17e5f671-d194-4dfb-9706-5516cb48c098"
	KimiOAuthAuthURL         = "https://www.kimi.com/code/authorize_device"
	KimiOAuthTokenURL        = "https://auth.kimi.com/api/oauth/token"
	KimiOAuthDeviceURL       = "https://auth.kimi.com/api/oauth/device_authorization"
	KimiOAuthVerificationURI = "https://www.kimi.com/code/authorize_device"

	DefaultQwenOAuthClientID = "f0304373b74a44d2b584a3fb70ca9e56"
	QwenOAuthDeviceURL       = "https://chat.qwen.ai/api/v1/oauth2/device/code"
	QwenOAuthTokenURL        = "https://chat.qwen.ai/api/v1/oauth2/token"
	QwenOAuthVerificationURI = "https://chat.qwen.ai/authorize"
)

// GitHubOAuthClientID returns the configured GitHub OAuth client_id
// (overridable via AGENTCC_GITHUB_OAUTH_CLIENT_ID).
func GitHubOAuthClientID() string {
	if v := strings.TrimSpace(os.Getenv("AGENTCC_GITHUB_OAUTH_CLIENT_ID")); v != "" {
		return v
	}
	return DefaultGitHubOAuthClientID
}

// XAIOAuthClientID returns the configured xAI OAuth client_id
// (overridable via AGENTCC_XAI_OAUTH_CLIENT_ID).
func XAIOAuthClientID() string {
	if v := strings.TrimSpace(os.Getenv("AGENTCC_XAI_OAUTH_CLIENT_ID")); v != "" {
		return v
	}
	return DefaultXAIOAuthClientID
}

// KimiOAuthClientID returns the configured Kimi OAuth client_id
// (overridable via AGENTCC_KIMI_OAUTH_CLIENT_ID).
func KimiOAuthClientID() string {
	if v := strings.TrimSpace(os.Getenv("AGENTCC_KIMI_OAUTH_CLIENT_ID")); v != "" {
		return v
	}
	return DefaultKimiOAuthClientID
}

// QwenOAuthClientID returns the configured Qwen OAuth client_id
// (overridable via AGENTCC_QWEN_OAUTH_CLIENT_ID).
func QwenOAuthClientID() string {
	if v := strings.TrimSpace(os.Getenv("AGENTCC_QWEN_OAUTH_CLIENT_ID")); v != "" {
		return v
	}
	return DefaultQwenOAuthClientID
}

// DevicePollPendingError reports that an RFC 8628 device authorization flow
// is still waiting for the user to approve the sign-in in their browser.
type DevicePollPendingError struct {
	Err      error
	State    string
	Interval int
}

func (e *DevicePollPendingError) Error() string {
	if e == nil || e.Err == nil {
		return ErrOAuthAuthorizationPending.Error()
	}
	return e.Err.Error()
}

func (e *DevicePollPendingError) Unwrap() error {
	if e == nil || e.Err == nil {
		return ErrOAuthAuthorizationPending
	}
	return e.Err
}

type pendingPeeker interface {
	PeekPendingOwned(state, workspaceID, ownerUserID string, now time.Time) (StoredPendingOAuth, bool, error)
}

type pendingUpdater interface {
	UpdatePendingIfExists(entry StoredPendingOAuth) (bool, error)
}

func isAllowedQwenResourceURL(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return false
	}
	if !strings.Contains(trimmed, "://") {
		trimmed = "https://" + strings.TrimLeft(trimmed, "/")
	}
	if !isSafeOAuthURL(trimmed) {
		return false
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" || !strings.EqualFold(u.Scheme, "https") {
		return false
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if host == "qwen.ai" || strings.HasSuffix(host, ".qwen.ai") {
		return true
	}
	if host == "dashscope.aliyuncs.com" || strings.HasSuffix(host, ".dashscope.aliyuncs.com") {
		return true
	}
	// Regional DashScope hosts such as dashscope-intl.aliyuncs.com or dashscope-us.aliyuncs.com.
	// Require a single label under .aliyuncs.com so arbitrary OSS bucket hosts are rejected.
	if strings.HasPrefix(host, "dashscope-") && strings.HasSuffix(host, ".aliyuncs.com") && strings.Count(host, ".") == 2 {
		return true
	}
	return false
}

// AnthropicOAuthClientID returns the configured Anthropic OAuth client_id
// (overridable via AGENTCC_ANTHROPIC_OAUTH_CLIENT_ID), defaulting to
// Anthropic's public PKCE client.
func AnthropicOAuthClientID() string {
	if v := strings.TrimSpace(os.Getenv("AGENTCC_ANTHROPIC_OAUTH_CLIENT_ID")); v != "" {
		return v
	}
	return DefaultAnthropicOAuthClientID
}

// OpenAICodexClientID returns the configured OpenAI Codex OAuth client_id
// (overridable via AGENTCC_OPENAI_CODEX_CLIENT_ID), defaulting to OpenAI's
// official public Codex CLI PKCE client.
func OpenAICodexClientID() string {
	if v := strings.TrimSpace(os.Getenv("AGENTCC_OPENAI_CODEX_CLIENT_ID")); v != "" {
		return v
	}
	return DefaultOpenAICodexClientID
}

// OAuthProviderSpec defines a documented official OAuth2 / OIDC provider configuration.
type OAuthProviderSpec struct {
	ID                 string   `json:"id"`
	DisplayName        string   `json:"display_name"`
	TargetProvider     string   `json:"target_provider"`
	AuthURL            string   `json:"auth_url"`
	TokenURL           string   `json:"token_url"`
	DeviceAuthURL      string   `json:"device_auth_url,omitempty"`
	VerificationURI    string   `json:"verification_uri,omitempty"`
	DefaultClientID    string   `json:"default_client_id,omitempty"`
	DefaultRedirectURI string   `json:"default_redirect_uri,omitempty"`
	DefaultScopes      []string `json:"default_scopes"`
	DefaultFlow        string   `json:"default_flow,omitempty"`
	SupportsPKCE       bool     `json:"supports_pkce"`
	SupportsDevice     bool     `json:"supports_device"`
	DeviceUsesPKCE     bool     `json:"device_uses_pkce,omitempty"`
}

// BuiltinOAuthProviders returns the documented official OAuth2 provider registry.
func BuiltinOAuthProviders() map[string]OAuthProviderSpec {
	return map[string]OAuthProviderSpec{
		"anthropic-oauth": {
			ID:                 "anthropic-oauth",
			DisplayName:        "Claude (Pro / Max)",
			TargetProvider:     "anthropic",
			AuthURL:            AnthropicOAuthAuthURL,
			TokenURL:           AnthropicOAuthTokenURL,
			DefaultClientID:    AnthropicOAuthClientID(),
			DefaultRedirectURI: AnthropicOAuthDefaultRedirectURI,
			DefaultScopes:      []string{"org:create_api_key", "user:profile", "user:inference", "user:mcp_servers", "user:sessions:claude_code", "user:file_upload"},
			SupportsPKCE:       true,
			SupportsDevice:     false,
		},
		"openai-codex": {
			ID:                 "openai-codex",
			DisplayName:        "OpenAI Codex (ChatGPT Plus / Pro)",
			TargetProvider:     "openai",
			AuthURL:            OpenAICodexAuthURL,
			TokenURL:           OpenAICodexTokenURL,
			DefaultClientID:    OpenAICodexClientID(),
			DefaultRedirectURI: OpenAICodexDefaultRedirectURI,
			DefaultScopes:      []string{"openid", "profile", "email", "offline_access"},
			SupportsPKCE:       true,
			SupportsDevice:     false,
		},
		"google-oauth": {
			ID:             "google-oauth",
			DisplayName:    "Google / Vertex AI OAuth2",
			TargetProvider: "google",
			AuthURL:        "https://accounts.google.com/o/oauth2/v2/auth",
			TokenURL:       "https://oauth2.googleapis.com/token",
			DeviceAuthURL:  "https://oauth2.googleapis.com/device/code",
			DefaultScopes:  []string{"openid", "email", "https://www.googleapis.com/auth/generative-language", "https://www.googleapis.com/auth/cloud-platform"},
			SupportsPKCE:   true,
			SupportsDevice: true,
		},
		"github-models": {
			ID:              "github-models",
			DisplayName:     "GitHub Models OAuth2",
			TargetProvider:  "github-models",
			AuthURL:         "https://github.com/login/oauth/authorize",
			TokenURL:        GitHubOAuthTokenURL,
			DeviceAuthURL:   GitHubOAuthDeviceURL,
			VerificationURI: GitHubOAuthVerificationURI,
			DefaultClientID: GitHubOAuthClientID(),
			DefaultScopes:   []string{"read:user", "models:read"},
			DefaultFlow:     "device_code",
			SupportsPKCE:    true,
			SupportsDevice:  true,
		},
		"xai-oauth": {
			ID:              "xai-oauth",
			DisplayName:     "xAI Grok OAuth2",
			TargetProvider:  "xai",
			AuthURL:         XAIOAuthAuthURL,
			TokenURL:        XAIOAuthTokenURL,
			DeviceAuthURL:   XAIOAuthDeviceURL,
			VerificationURI: XAIOAuthVerificationURI,
			DefaultClientID: XAIOAuthClientID(),
			DefaultScopes:   []string{"openid", "profile", "email", "offline_access", "grok-cli:access", "api:access"},
			DefaultFlow:     "device_code",
			SupportsPKCE:    true,
			SupportsDevice:  true,
		},
		"kimi-oauth": {
			ID:              "kimi-oauth",
			DisplayName:     "Kimi / Moonshot OAuth2",
			TargetProvider:  "kimi",
			AuthURL:         KimiOAuthAuthURL,
			TokenURL:        KimiOAuthTokenURL,
			DeviceAuthURL:   KimiOAuthDeviceURL,
			VerificationURI: KimiOAuthVerificationURI,
			DefaultClientID: KimiOAuthClientID(),
			DefaultScopes:   []string{},
			DefaultFlow:     "device_code",
			SupportsPKCE:    false,
			SupportsDevice:  true,
		},
		"openrouter-oauth": {
			ID:             "openrouter-oauth",
			DisplayName:    "OpenRouter OAuth2 PKCE",
			TargetProvider: "openrouter",
			AuthURL:        "https://openrouter.ai/auth",
			TokenURL:       "https://openrouter.ai/api/v1/auth/keys",
			DefaultScopes:  []string{},
			SupportsPKCE:   true,
			SupportsDevice: false,
		},
		"azure-entra": {
			ID:             "azure-entra",
			DisplayName:    "Microsoft Azure Entra ID",
			TargetProvider: "azure",
			AuthURL:        "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
			TokenURL:       "https://login.microsoftonline.com/common/oauth2/v2.0/token",
			DeviceAuthURL:  "https://login.microsoftonline.com/common/oauth2/v2.0/devicecode",
			DefaultScopes:  []string{"openid", "profile", "offline_access", "https://cognitiveservices.azure.com/.default"},
			SupportsPKCE:   true,
			SupportsDevice: true,
		},
		"qwen-oauth": {
			ID:              "qwen-oauth",
			DisplayName:     "Qwen / Alibaba Cloud OAuth2",
			TargetProvider:  "qwen",
			AuthURL:         "https://chat.qwen.ai/api/v1/oauth2/authorize",
			TokenURL:        QwenOAuthTokenURL,
			DeviceAuthURL:   QwenOAuthDeviceURL,
			VerificationURI: QwenOAuthVerificationURI,
			DefaultClientID: QwenOAuthClientID(),
			DefaultScopes:   []string{"openid", "profile", "email", "model.completion"},
			DefaultFlow:     "device_code",
			SupportsPKCE:    true,
			SupportsDevice:  true,
			DeviceUsesPKCE:  true,
		},
		"custom-oidc": {
			ID:             "custom-oidc",
			DisplayName:    "Custom OIDC Provider",
			TargetProvider: "custom",
			DefaultScopes:  []string{"openid", "profile", "offline_access"},
			SupportsPKCE:   true,
			SupportsDevice: false,
		},
	}
}

// NormalizeOAuthProviderID maps short provider IDs (e.g. "anthropic", "openai", "google") to their OAuth spec ID.
func NormalizeOAuthProviderID(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "anthropic", "anthropic-oauth", "claude", "claude-oauth", "claude-pro", "claude-max":
		return "anthropic-oauth"
	case "openai", "codex", "chatgpt", "openai-codex", "openai-oidc":
		return "openai-codex"
	case "google", "gemini":
		return "google-oauth"
	case "github":
		return "github-models"
	case "xai", "grok":
		return "xai-oauth"
	case "kimi", "moonshot":
		return "kimi-oauth"
	case "openrouter":
		return "openrouter-oauth"
	case "azure":
		return "azure-entra"
	case "qwen", "qwen-oauth", "dashscope":
		return "qwen-oauth"
	case "custom":
		return "custom-oidc"
	default:
		return strings.ToLower(strings.TrimSpace(raw))
	}
}

// OAuthStartRequest initiates an official OAuth2 PKCE (or device-code) authorization flow.
type OAuthStartRequest struct {
	Provider      string   `json:"provider"`
	Label         string   `json:"label,omitempty"`
	Scope         Scope    `json:"scope,omitempty"`
	ClientID      string   `json:"client_id,omitempty"`
	ClientSecret  string   `json:"client_secret,omitempty"`
	RedirectURI   string   `json:"redirect_uri,omitempty"`
	AuthURL       string   `json:"auth_url,omitempty"`
	TokenURL      string   `json:"token_url,omitempty"`
	BaseURL       string   `json:"base_url,omitempty"`
	Scopes        []string `json:"scopes,omitempty"`
	Models        []string `json:"models,omitempty"`
	Priority      int      `json:"priority,omitempty"`
	Weight        int      `json:"weight,omitempty"`
	DailyTokenCap int64    `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap float64  `json:"monthly_usd_cap,omitempty"`
	Strategy      Strategy `json:"strategy,omitempty"`
	Flow          string   `json:"flow,omitempty"` // "pkce" (default) or "device_code"
}

// OAuthStartResponse returns the authorization URL, CSRF state, and PKCE S256 challenge
// (or RFC 8628 device verification fields when Flow is "device_code").
type OAuthStartResponse struct {
	Provider                string    `json:"provider"`
	Flow                    string    `json:"flow"`
	AuthorizationURL        string    `json:"authorization_url"`
	RedirectURI             string    `json:"redirect_uri,omitempty"`
	NeedsManualCallback     bool      `json:"needs_manual_callback,omitempty"`
	State                   string    `json:"state"`
	CodeChallenge           string    `json:"code_challenge"`
	CodeChallengeMethod     string    `json:"code_challenge_method"`
	UserCode                string    `json:"user_code,omitempty"`
	VerificationURI         string    `json:"verification_uri,omitempty"`
	VerificationURIComplete string    `json:"verification_uri_complete,omitempty"`
	Interval                int       `json:"interval,omitempty"`
	ExpiresAt               time.Time `json:"expires_at"`
	Scopes                  []string  `json:"scopes"`
}

// OAuthExchangeRequest completes a PKCE flow via pasted callback_url or explicit state + code.
type OAuthExchangeRequest struct {
	State       string `json:"state,omitempty"`
	Code        string `json:"code,omitempty"`
	CallbackURL string `json:"callback_url,omitempty"`
}

// OpenAICodexClaims holds non-authoritative display & routing metadata extracted
// from OpenAI Codex OAuth JWT payloads (never trusted for authentication).
type OpenAICodexClaims struct {
	Email            string
	ChatGPTAccountID string
	PlanType         string
}

// OAuthCallbackResult is returned when a callback successfully exchanges a code for tokens.
type OAuthCallbackResult struct {
	Account     *AccountView        `json:"account"`
	Provider    string              `json:"provider"`
	State       string              `json:"state"`
	Credentials *CredentialMaterial `json:"credentials,omitempty"`
	// ModelsSync is "pending" when the account's models are still being read.
	ModelsSync string `json:"models_sync,omitempty"`
}

type oauthPendingState struct {
	State          string
	Flow           string `json:"flow,omitempty"`
	DeviceCode     string `json:"device_code,omitempty"`
	Interval       int    `json:"interval,omitempty"`
	BaseURL        string `json:"base_url,omitempty"`
	DeviceUsesPKCE bool   `json:"device_uses_pkce,omitempty"`
	CodeVerifier   string
	CodeChallenge  string
	WorkspaceID    string
	OwnerUserID    string
	Provider       string
	TargetProv     string
	Label          string
	Scope          Scope
	ClientID       string
	ClientSecret   string
	RedirectURI    string
	TokenURL       string
	Scopes         []string
	Models         []string
	Priority       int
	Weight         int
	DailyTokenCap  int64
	MonthlyUSDCap  float64
	Strategy       Strategy
	ExpiresAt      time.Time
}

type oauthTokenResponse struct {
	AccessToken  string `json:"access_token"`
	RefreshToken string `json:"refresh_token"`
	TokenType    string `json:"token_type"`
	IDToken      string `json:"id_token"`
	ExpiresIn    int64  `json:"expires_in"`
	Key          string `json:"key"` // OpenRouter PKCE returns "key"
	ResourceURL  string `json:"resource_url"`
	Error        string `json:"error"`
	ErrorDesc    string `json:"error_description"`
	// Scope is what was granted. It is not part of the token, so one of another
	// form must not fail the sign-in.
	Scope json.RawMessage `json:"scope"`
}

// keepGrantedScopes makes the scopes of p those that the provider granted, when
// it names them, instead of those that were asked for. GitHub's stay as asked:
// Copilot falls back to GitHub Models by them, and GitHub leaves out of its
// answer a scope that it does not know.
func (tok *oauthTokenResponse) keepGrantedScopes(p *oauthPendingState) {
	var text string
	if json.Unmarshal(tok.Scope, &text) != nil || p.Provider == "github-models" {
		return
	}
	granted := strings.FieldsFunc(text, func(r rune) bool { return r == ' ' || r == ',' })
	if len(granted) > 0 && validateOAuthScopes(granted) == nil {
		p.Scopes = granted
	}
}

type deviceAuthResponse struct {
	DeviceCode              string `json:"device_code"`
	DeviceAuthID            string `json:"device_auth_id"`
	UserCode                string `json:"user_code"`
	VerificationURI         string `json:"verification_uri"`
	VerificationURIComplete string `json:"verification_uri_complete"`
	ExpiresIn               int    `json:"expires_in"`
	Interval                int    `json:"interval"`
	Error                   string `json:"error"`
	ErrorDesc               string `json:"error_description"`
}

type refreshCall struct {
	done chan struct{}
	mat  CredentialMaterial
	err  error
}

// OAuthManager manages OAuth2 PKCE state lifecycles, code exchange, and single-flight token refresh.
type OAuthManager struct {
	mu                     sync.Mutex
	providers              map[string]OAuthProviderSpec
	pending                map[string]*oauthPendingState
	vault                  *Vault
	pendingStore           PendingOAuthStore
	httpClient             *http.Client
	stateTTL               time.Duration
	maxPendingPerUser      int
	maxPendingPerWorkspace int
	maxPendingGlobal       int
	now                    func() time.Time
	refreshMu              sync.Mutex
	refreshGroup           map[string]*refreshCall
	refreshBackoff         map[string]time.Time
}

// NewOAuthManager constructs an OAuthManager with the built-in official provider registry.
func NewOAuthManager(httpClient *http.Client) *OAuthManager {
	return &OAuthManager{
		providers:              BuiltinOAuthProviders(),
		pending:                make(map[string]*oauthPendingState),
		httpClient:             wrapHTTPClientNoRedirect(httpClient, 15*time.Second),
		stateTTL:               defaultStateTTL,
		maxPendingPerUser:      DefaultMaxPendingPerUser,
		maxPendingPerWorkspace: DefaultMaxPendingPerWorkspace,
		maxPendingGlobal:       DefaultMaxPendingGlobal,
		now:                    time.Now,
		refreshGroup:           make(map[string]*refreshCall),
		refreshBackoff:         make(map[string]time.Time),
	}
}

// SetPendingStore attaches a durable encrypted PendingOAuthStore (FileStore or RedisStore)
// so OAuth PKCE states survive restarts and can be exchanged on any gateway replica.
func (m *OAuthManager) SetPendingStore(v *Vault, s PendingOAuthStore) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.vault = v
	m.pendingStore = s
}

// SetPendingLimits configures the per-user, per-workspace, and global caps on
// active OAuth pending states. Non-positive values keep the existing limit.
func (m *OAuthManager) SetPendingLimits(perUser, perWorkspace, global int) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if perUser > 0 {
		m.maxPendingPerUser = perUser
	}
	if perWorkspace > 0 {
		m.maxPendingPerWorkspace = perWorkspace
	}
	if global > 0 {
		m.maxPendingGlobal = global
	}
}

// SweepExpired evicts all expired pending OAuth states and returns the count evicted.
func (m *OAuthManager) SweepExpired() int {
	now := m.now()
	m.mu.Lock()
	before := len(m.pending)
	m.evictExpiredLocked(now)
	evicted := before - len(m.pending)
	ps := m.pendingStore
	m.mu.Unlock()
	if ps != nil {
		evicted += ps.SweepExpiredPending(now)
	}
	return evicted
}

// PendingCount returns the current number of non-expired pending OAuth states.
func (m *OAuthManager) PendingCount() int {
	now := m.now()
	m.mu.Lock()
	m.evictExpiredLocked(now)
	local := len(m.pending)
	ps := m.pendingStore
	m.mu.Unlock()
	if ps != nil {
		global, _, _ := ps.CountPending("", "", now)
		return local + global
	}
	return local
}

// SpecFor returns the registered OAuthProviderSpec for raw provider ID if known.
func (m *OAuthManager) SpecFor(raw string) (OAuthProviderSpec, bool) {
	provKey := NormalizeOAuthProviderID(raw)
	m.mu.Lock()
	defer m.mu.Unlock()
	spec, ok := m.providers[provKey]
	return spec, ok
}

// Providers returns a copy of the registered OAuth2 providers.
func (m *OAuthManager) Providers() []OAuthProviderSpec {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]OAuthProviderSpec, 0, len(m.providers))
	for _, p := range m.providers {
		out = append(out, p)
	}
	return out
}

// RegisterProvider allows registering or overriding a provider spec (useful for tests or custom OIDC).
func (m *OAuthManager) RegisterProvider(spec OAuthProviderSpec) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.providers[strings.ToLower(strings.TrimSpace(spec.ID))] = spec
}

// GeneratePKCES256 generates a cryptographically random RFC 7636 verifier and S256 challenge.
func GeneratePKCES256() (verifier, challenge string, err error) {
	buf := make([]byte, 32)
	if _, err = io.ReadFull(rand.Reader, buf); err != nil {
		return "", "", fmt.Errorf("generating pkce verifier: %w", err)
	}
	verifier = base64.RawURLEncoding.EncodeToString(buf)
	sum := sha256.Sum256([]byte(verifier))
	challenge = base64.RawURLEncoding.EncodeToString(sum[:])
	return verifier, challenge, nil
}

// VerifyPKCES256 verifies that verifier hashes (SHA-256 base64url) to challenge in constant time.
func VerifyPKCES256(verifier, challenge string) bool {
	if verifier == "" || challenge == "" {
		return false
	}
	sum := sha256.Sum256([]byte(verifier))
	expected := base64.RawURLEncoding.EncodeToString(sum[:])
	return subtle.ConstantTimeCompare([]byte(expected), []byte(challenge)) == 1
}

func generateOAuthState() (string, error) {
	buf := make([]byte, 32)
	if _, err := io.ReadFull(rand.Reader, buf); err != nil {
		return "", fmt.Errorf("generating oauth state: %w", err)
	}
	return base64.RawURLEncoding.EncodeToString(buf), nil
}

// StartAuthorization creates a PKCE S256 (or RFC 8628 device-code) authorization session bound to caller.
func (m *OAuthManager) StartAuthorization(caller Caller, req OAuthStartRequest) (*OAuthStartResponse, error) {
	return m.StartAuthorizationWithContext(context.Background(), caller, req)
}

// StartAuthorizationWithContext creates a PKCE S256 or RFC 8628 device-code
// authorization session bound to caller, honoring ctx for outbound device-code requests.
func (m *OAuthManager) StartAuthorizationWithContext(ctx context.Context, caller Caller, req OAuthStartRequest) (*OAuthStartResponse, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	provKey := NormalizeOAuthProviderID(req.Provider)
	m.mu.Lock()
	spec, ok := m.providers[provKey]
	m.mu.Unlock()
	if !ok {
		return nil, fmt.Errorf("%w: %s", ErrUnsupportedProvider, req.Provider)
	}

	authURL := spec.AuthURL
	tokenURL := spec.TokenURL
	if provKey == "custom-oidc" {
		authURL = strings.TrimSpace(req.AuthURL)
		tokenURL = strings.TrimSpace(req.TokenURL)
		if authURL == "" || tokenURL == "" {
			return nil, fmt.Errorf("%w: custom-oidc requires auth_url and token_url", ErrInvalidInput)
		}
	} else {
		// Built-in providers have pinned auth_url and token_url. Reject any custom override
		// to prevent SSRF and workspace client_secret exfiltration.
		if reqAuth := strings.TrimSpace(req.AuthURL); reqAuth != "" && reqAuth != spec.AuthURL {
			return nil, fmt.Errorf("%w: custom auth_url override is not allowed for built-in provider %s", ErrInvalidInput, provKey)
		}
		if reqTok := strings.TrimSpace(req.TokenURL); reqTok != "" && reqTok != spec.TokenURL {
			return nil, fmt.Errorf("%w: custom token_url override is not allowed for built-in provider %s", ErrInvalidInput, provKey)
		}
	}

	baseURL := strings.TrimRight(strings.TrimSpace(req.BaseURL), "/")
	if len(baseURL) > maxBaseURLLength {
		return nil, fmt.Errorf("%w: base_url exceeds maximum length (%d)", ErrInvalidInput, maxBaseURLLength)
	}
	if baseURL != "" {
		if provKey != "custom-oidc" && provKey != "azure-entra" {
			return nil, fmt.Errorf("%w: base_url override is not allowed for built-in provider %s", ErrInvalidInput, provKey)
		}
		if !IsAllowedProviderBaseURL(spec.TargetProvider, AuthTypeOAuth2, provKey, baseURL) {
			return nil, fmt.Errorf("%w: base_url must use https and an allowed host for provider %s", ErrInvalidInput, provKey)
		}
	} else if provKey == "azure-entra" {
		return nil, fmt.Errorf("%w: base_url is required for provider %s", ErrInvalidInput, provKey)
	}

	clientID := strings.TrimSpace(req.ClientID)
	clientSecret := strings.TrimSpace(req.ClientSecret)
	redirectURI := strings.TrimSpace(req.RedirectURI)
	if len(clientID) > maxClientIDLength {
		return nil, fmt.Errorf("%w: client_id exceeds maximum length (%d)", ErrInvalidInput, maxClientIDLength)
	}
	if len(clientSecret) > maxSecretLength {
		return nil, fmt.Errorf("%w: client_secret exceeds maximum length (%d)", ErrInvalidInput, maxSecretLength)
	}
	if len(redirectURI) > maxBaseURLLength {
		return nil, fmt.Errorf("%w: redirect_uri exceeds maximum length (%d)", ErrInvalidInput, maxBaseURLLength)
	}
	if len(strings.TrimSpace(req.Label)) > maxLabelLength {
		return nil, fmt.Errorf("%w: label exceeds maximum length (%d)", ErrInvalidInput, maxLabelLength)
	}
	if err := validateOAuthScopes(req.Scopes); err != nil {
		return nil, err
	}

	requestedFlow := strings.ToLower(strings.TrimSpace(req.Flow))
	if requestedFlow != "" && requestedFlow != "pkce" && requestedFlow != "device_code" {
		return nil, fmt.Errorf("%w: unsupported oauth flow %q", ErrInvalidInput, req.Flow)
	}
	flow := requestedFlow
	if flow == "" {
		if provKey == "kimi-oauth" || (spec.DefaultFlow == "device_code" && clientID == "" && spec.SupportsDevice && strings.TrimSpace(spec.DeviceAuthURL) != "") {
			flow = "device_code"
		} else {
			flow = "pkce"
		}
	}

	scope, err := NormalizeScope(req.Scope)
	if err != nil {
		return nil, err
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
	var modelsList []string
	if len(req.Models) > 0 {
		modelsList, err = validateModels(req.Models)
		if err != nil {
			return nil, err
		}
	}
	strategy, err := NormalizeStrategy(req.Strategy)
	if err != nil {
		return nil, err
	}
	scopes := req.Scopes
	if len(scopes) == 0 {
		scopes = append([]string(nil), spec.DefaultScopes...)
	}
	label := strings.TrimSpace(req.Label)
	if label == "" {
		label = spec.DisplayName
	}

	if flow == "device_code" {
		if !spec.SupportsDevice || strings.TrimSpace(spec.DeviceAuthURL) == "" {
			return nil, fmt.Errorf("%w: device_code flow is not supported for %s", ErrInvalidInput, provKey)
		}
		if clientID == "" {
			clientID = strings.TrimSpace(spec.DefaultClientID)
		}
		if clientID == "" {
			return nil, fmt.Errorf("%w: %s", ErrOAuthClientNotConfigured, provKey)
		}
		return m.startDeviceAuthorization(ctx, caller, provKey, spec, tokenURL, clientID, clientSecret, baseURL, label, scope, scopes, modelsList, strategy, req)
	}

	if !spec.SupportsPKCE && spec.SupportsDevice {
		return nil, fmt.Errorf("%w: pkce flow is not supported for %s", ErrInvalidInput, provKey)
	}
	if !isSafeOAuthURL(authURL) || !isSafeOAuthURL(tokenURL) {
		return nil, fmt.Errorf("%w: oauth urls must use https and a public host", ErrInvalidInput)
	}

	needsManualCallback := false

	if provKey == "openai-codex" {
		defaultCodexClientID := OpenAICodexClientID()
		if clientID == "" {
			clientID = defaultCodexClientID
		}
		isOfficialCodexPublic := clientID == defaultCodexClientID && clientSecret == ""
		if isOfficialCodexPublic && redirectURI == "" {
			redirectURI = OpenAICodexDefaultRedirectURI
		}
		if redirectURI == OpenAICodexDefaultRedirectURI && isOfficialCodexPublic {
			needsManualCallback = true
		} else if redirectURI != "" && !isSafeOAuthRedirectURI(redirectURI) {
			return nil, fmt.Errorf("%w: redirect_uri must use https and a public host (or localhost)", ErrInvalidInput)
		}
	} else if provKey == "anthropic-oauth" {
		defaultAnthropicClientID := AnthropicOAuthClientID()
		if clientID == "" {
			clientID = defaultAnthropicClientID
		}
		isOfficialAnthropicPublic := clientID == defaultAnthropicClientID && clientSecret == ""
		if isOfficialAnthropicPublic {
			redirectURI = AnthropicOAuthDefaultRedirectURI
		}
		if redirectURI == AnthropicOAuthDefaultRedirectURI && isOfficialAnthropicPublic {
			needsManualCallback = true
		} else if redirectURI != "" && !isSafeOAuthRedirectURI(redirectURI) {
			return nil, fmt.Errorf("%w: redirect_uri must use https and a public host (or localhost)", ErrInvalidInput)
		}
	} else if redirectURI != "" && !isSafeOAuthRedirectURI(redirectURI) {
		return nil, fmt.Errorf("%w: redirect_uri must use https and a public host (or localhost)", ErrInvalidInput)
	}

	if clientID == "" && provKey != "openrouter-oauth" {
		return nil, fmt.Errorf("%w: %s", ErrOAuthClientNotConfigured, provKey)
	}

	verifier, challenge, err := GeneratePKCES256()
	if err != nil {
		return nil, err
	}
	state, err := generateOAuthState()
	if err != nil {
		return nil, err
	}

	u, err := url.Parse(authURL)
	if err != nil {
		return nil, fmt.Errorf("%w: invalid auth_url", ErrInvalidInput)
	}
	q := u.Query()
	if provKey == "openrouter-oauth" {
		if redirectURI != "" {
			cbWithState := redirectURI
			if parsedCB, cbErr := url.Parse(redirectURI); cbErr == nil {
				cbQ := parsedCB.Query()
				if cbQ.Get("state") == "" {
					cbQ.Set("state", state)
					parsedCB.RawQuery = cbQ.Encode()
				}
				cbWithState = parsedCB.String()
			}
			q.Set("callback_url", cbWithState)
		}
		q.Set("code_challenge", challenge)
		q.Set("code_challenge_method", "S256")
		q.Set("state", state)
	} else {
		q.Set("response_type", "code")
		if clientID != "" {
			q.Set("client_id", clientID)
		}
		if redirectURI != "" {
			q.Set("redirect_uri", redirectURI)
		}
		if len(scopes) > 0 {
			q.Set("scope", strings.Join(scopes, " "))
		}
		q.Set("state", state)
		q.Set("code_challenge", challenge)
		q.Set("code_challenge_method", "S256")
		if provKey == "google-oauth" {
			q.Set("access_type", "offline")
			q.Set("prompt", "consent")
		}
		if provKey == "openai-codex" {
			q.Set("id_token_add_organizations", "true")
			q.Set("codex_cli_simplified_flow", "true")
			q.Set("originator", "codex_cli_rs")
		}
		if provKey == "anthropic-oauth" && redirectURI == AnthropicOAuthDefaultRedirectURI {
			q.Set("code", "true")
		}
	}
	u.RawQuery = q.Encode()

	now := m.now()
	expiresAt := now.Add(m.stateTTL)

	pending := &oauthPendingState{
		State:         state,
		Flow:          "pkce",
		BaseURL:       baseURL,
		CodeVerifier:  verifier,
		CodeChallenge: challenge,
		WorkspaceID:   caller.WorkspaceID,
		OwnerUserID:   caller.UserID,
		Provider:      provKey,
		TargetProv:    spec.TargetProvider,
		Label:         label,
		Scope:         scope,
		ClientID:      clientID,
		ClientSecret:  clientSecret,
		RedirectURI:   redirectURI,
		TokenURL:      tokenURL,
		Scopes:        scopes,
		Models:        modelsList,
		Priority:      req.Priority,
		Weight:        req.Weight,
		DailyTokenCap: req.DailyTokenCap,
		MonthlyUSDCap: req.MonthlyUSDCap,
		Strategy:      strategy,
		ExpiresAt:     expiresAt,
	}

	if err := m.savePendingState(caller, pending, now); err != nil {
		return nil, err
	}

	return &OAuthStartResponse{
		Provider:            provKey,
		Flow:                "pkce",
		AuthorizationURL:    u.String(),
		RedirectURI:         redirectURI,
		NeedsManualCallback: needsManualCallback,
		State:               state,
		CodeChallenge:       challenge,
		CodeChallengeMethod: "S256",
		ExpiresAt:           expiresAt,
		Scopes:              scopes,
	}, nil
}

func (m *OAuthManager) startDeviceAuthorization(
	ctx context.Context,
	caller Caller,
	provKey string,
	spec OAuthProviderSpec,
	tokenURL string,
	clientID string,
	clientSecret string,
	baseURL string,
	label string,
	scope Scope,
	scopes []string,
	modelsList []string,
	strategy Strategy,
	req OAuthStartRequest,
) (*OAuthStartResponse, error) {
	if !isSafeOAuthURL(spec.DeviceAuthURL) || !isSafeOAuthURL(tokenURL) {
		return nil, fmt.Errorf("%w: oauth urls must use https and a public host", ErrInvalidInput)
	}
	// Enforce pending-state quotas before making an outbound device-authorization request.
	m.mu.Lock()
	if err := m.checkPendingQuotaLocked(caller, m.now()); err != nil {
		m.mu.Unlock()
		return nil, err
	}
	m.mu.Unlock()
	form := url.Values{}
	form.Set("client_id", clientID)
	if len(scopes) > 0 {
		form.Set("scope", strings.Join(scopes, " "))
	}
	var verifier, challenge, challengeMethod string
	if spec.DeviceUsesPKCE {
		var pkceErr error
		verifier, challenge, pkceErr = GeneratePKCES256()
		if pkceErr != nil {
			return nil, pkceErr
		}
		challengeMethod = "S256"
		form.Set("code_challenge", challenge)
		form.Set("code_challenge_method", "S256")
	}

	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, spec.DeviceAuthURL, strings.NewReader(form.Encode()))
	if err != nil {
		return nil, fmt.Errorf("%w: failed to build device authorization request", ErrOAuthExchangeFailed)
	}
	httpReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	httpReq.Header.Set("Accept", "application/json")

	resp, err := m.httpClient.Do(httpReq)
	if err != nil {
		return nil, fmt.Errorf("%w: device authorization request failed", ErrOAuthExchangeFailed)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		return nil, fmt.Errorf("%w: unexpected device authorization redirect (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, 256<<10))
	if err != nil {
		return nil, ErrOAuthExchangeFailed
	}
	defer ZeroBytes(body)

	var dResp deviceAuthResponse
	if err := json.Unmarshal(body, &dResp); err != nil {
		return nil, fmt.Errorf("%w: invalid device authorization response (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 || dResp.Error != "" {
		return nil, fmt.Errorf("%w: device authorization status %d (%s)", ErrOAuthExchangeFailed, resp.StatusCode, dResp.Error)
	}
	deviceCode := strings.TrimSpace(dResp.DeviceCode)
	if deviceCode == "" {
		deviceCode = strings.TrimSpace(dResp.DeviceAuthID)
	}
	if deviceCode == "" {
		return nil, fmt.Errorf("%w: empty device_code returned (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}
	verificationURI := strings.TrimSpace(dResp.VerificationURI)
	if verificationURI == "" {
		verificationURI = strings.TrimSpace(spec.VerificationURI)
	}
	if !isSafeOAuthURL(verificationURI) {
		return nil, fmt.Errorf("%w: unsafe verification_uri returned (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}
	verificationURIComplete := strings.TrimSpace(dResp.VerificationURIComplete)
	if verificationURIComplete != "" && !isSafeOAuthURL(verificationURIComplete) {
		return nil, fmt.Errorf("%w: unsafe verification_uri_complete returned (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}
	expiresIn := dResp.ExpiresIn
	if expiresIn <= 0 {
		expiresIn = 900
	}
	if expiresIn < 60 {
		expiresIn = 60
	}
	if expiresIn > 1800 {
		expiresIn = 1800
	}
	interval := dResp.Interval
	if interval <= 0 {
		interval = 5
	}
	if interval < 2 {
		interval = 2
	}
	if interval > 30 {
		interval = 30
	}

	state, err := generateOAuthState()
	if err != nil {
		return nil, err
	}
	now := m.now()
	expiresAt := now.Add(time.Duration(expiresIn) * time.Second)

	pending := &oauthPendingState{
		State:          state,
		Flow:           "device_code",
		DeviceCode:     deviceCode,
		Interval:       interval,
		BaseURL:        baseURL,
		DeviceUsesPKCE: spec.DeviceUsesPKCE,
		CodeVerifier:   verifier,
		CodeChallenge:  challenge,
		WorkspaceID:    caller.WorkspaceID,
		OwnerUserID:    caller.UserID,
		Provider:       provKey,
		TargetProv:     spec.TargetProvider,
		Label:          label,
		Scope:          scope,
		ClientID:       clientID,
		ClientSecret:   clientSecret,
		TokenURL:       tokenURL,
		Scopes:         scopes,
		Models:         modelsList,
		Priority:       req.Priority,
		Weight:         req.Weight,
		DailyTokenCap:  req.DailyTokenCap,
		MonthlyUSDCap:  req.MonthlyUSDCap,
		Strategy:       strategy,
		ExpiresAt:      expiresAt,
	}
	if err := m.savePendingState(caller, pending, now); err != nil {
		return nil, err
	}

	authURLOut := verificationURIComplete
	if authURLOut == "" {
		authURLOut = verificationURI
	}
	return &OAuthStartResponse{
		Provider:                provKey,
		Flow:                    "device_code",
		AuthorizationURL:        authURLOut,
		State:                   state,
		CodeChallenge:           challenge,
		CodeChallengeMethod:     challengeMethod,
		UserCode:                strings.TrimSpace(dResp.UserCode),
		VerificationURI:         verificationURI,
		VerificationURIComplete: verificationURIComplete,
		Interval:                interval,
		ExpiresAt:               expiresAt,
		Scopes:                  scopes,
	}, nil
}

func (m *OAuthManager) checkPendingQuotaLocked(caller Caller, now time.Time) error {
	m.evictExpiredLocked(now)
	globalCount := len(m.pending)
	wsCount := 0
	userCount := 0
	for _, st := range m.pending {
		if st.WorkspaceID == caller.WorkspaceID {
			wsCount++
			if caller.UserID != "" && st.OwnerUserID == caller.UserID {
				userCount++
			}
		}
	}
	if m.pendingStore != nil {
		g, w, uCount := m.pendingStore.CountPending(caller.WorkspaceID, caller.UserID, now)
		globalCount += g
		wsCount += w
		userCount += uCount
	}
	if m.maxPendingGlobal > 0 && globalCount >= m.maxPendingGlobal {
		return fmt.Errorf("%w: global pending OAuth state limit reached (%d)", ErrQuotaExceeded, m.maxPendingGlobal)
	}
	if m.maxPendingPerWorkspace > 0 && wsCount >= m.maxPendingPerWorkspace {
		return fmt.Errorf("%w: workspace pending OAuth state limit reached (%d)", ErrQuotaExceeded, m.maxPendingPerWorkspace)
	}
	if m.maxPendingPerUser > 0 && userCount >= m.maxPendingPerUser {
		return fmt.Errorf("%w: user pending OAuth state limit reached (%d)", ErrQuotaExceeded, m.maxPendingPerUser)
	}
	return nil
}

func (m *OAuthManager) savePendingState(caller Caller, pending *oauthPendingState, now time.Time) error {
	m.mu.Lock()
	if err := m.checkPendingQuotaLocked(caller, now); err != nil {
		m.mu.Unlock()
		return err
	}
	ps := m.pendingStore
	v := m.vault
	if ps != nil && v != nil {
		raw, err := json.Marshal(pending)
		if err != nil {
			m.mu.Unlock()
			return fmt.Errorf("marshaling pending oauth state: %w", err)
		}
		ct, err := v.EncryptRaw(caller.WorkspaceID, "oauth-pending:"+pending.State, raw)
		ZeroBytes(raw)
		if err != nil {
			m.mu.Unlock()
			return err
		}
		if err := ps.PutPending(StoredPendingOAuth{
			State:       pending.State,
			WorkspaceID: caller.WorkspaceID,
			OwnerUserID: caller.UserID,
			Ciphertext:  ct,
			ExpiresAt:   pending.ExpiresAt,
		}); err != nil {
			m.mu.Unlock()
			return err
		}
	} else {
		m.pending[pending.State] = pending
	}
	m.mu.Unlock()
	return nil
}

// restorePendingState re-inserts a pending OAuth state that was consumed by a
// fallback store without PeekPendingOwned support.
func (m *OAuthManager) restorePendingState(pending *oauthPendingState) error {
	m.mu.Lock()
	ps := m.pendingStore
	v := m.vault
	if ps == nil || v == nil {
		cp := *pending
		m.pending[pending.State] = &cp
		m.mu.Unlock()
		return nil
	}
	m.mu.Unlock()

	raw, err := json.Marshal(pending)
	if err != nil {
		return fmt.Errorf("marshaling pending oauth state: %w", err)
	}
	ct, err := v.EncryptRaw(pending.WorkspaceID, "oauth-pending:"+pending.State, raw)
	ZeroBytes(raw)
	if err != nil {
		return err
	}
	return ps.PutPending(StoredPendingOAuth{
		State:       pending.State,
		WorkspaceID: pending.WorkspaceID,
		OwnerUserID: pending.OwnerUserID,
		Ciphertext:  ct,
		ExpiresAt:   pending.ExpiresAt,
	})
}

func (m *OAuthManager) updatePendingState(pending *oauthPendingState) error {
	m.mu.Lock()
	ps := m.pendingStore
	v := m.vault
	if _, inMem := m.pending[pending.State]; inMem {
		cp := *pending
		m.pending[pending.State] = &cp
		m.mu.Unlock()
		return nil
	}
	if ps == nil || v == nil {
		m.mu.Unlock()
		return nil
	}
	m.mu.Unlock()

	raw, err := json.Marshal(pending)
	if err != nil {
		return fmt.Errorf("marshaling pending oauth state: %w", err)
	}
	ct, err := v.EncryptRaw(pending.WorkspaceID, "oauth-pending:"+pending.State, raw)
	ZeroBytes(raw)
	if err != nil {
		return err
	}
	entry := StoredPendingOAuth{
		State:       pending.State,
		WorkspaceID: pending.WorkspaceID,
		OwnerUserID: pending.OwnerUserID,
		Ciphertext:  ct,
		ExpiresAt:   pending.ExpiresAt,
	}
	if updater, ok := ps.(pendingUpdater); ok {
		_, err = updater.UpdatePendingIfExists(entry)
		return err
	}
	return ps.PutPending(entry)
}

func (m *OAuthManager) peekPendingState(caller Caller, state string, now time.Time) (pending *oauthPendingState, consumedFallback bool, found bool, err error) {
	m.mu.Lock()
	p, ok := m.pending[state]
	if ok {
		if p.WorkspaceID != caller.WorkspaceID || (p.OwnerUserID != "" && p.OwnerUserID != caller.UserID) {
			m.mu.Unlock()
			return nil, false, false, ErrForbidden
		}
		if now.After(p.ExpiresAt) {
			delete(m.pending, state)
			isDevice := p.Flow == "device_code"
			m.mu.Unlock()
			if isDevice {
				return nil, false, false, ErrOAuthExpiredToken
			}
			return nil, false, false, ErrInvalidOAuthState
		}
		cp := *p
		m.mu.Unlock()
		return &cp, false, true, nil
	}
	m.evictExpiredLocked(now)
	ps := m.pendingStore
	v := m.vault
	m.mu.Unlock()

	if ps == nil || v == nil {
		return nil, false, false, nil
	}
	var stored StoredPendingOAuth
	if peeker, ok := ps.(pendingPeeker); ok {
		stored, found, err = peeker.PeekPendingOwned(state, caller.WorkspaceID, caller.UserID, now)
	} else {
		stored, found, err = ps.ConsumePendingOwned(state, caller.WorkspaceID, caller.UserID, now)
		consumedFallback = found && err == nil
	}
	if err != nil {
		if errors.Is(err, ErrForbidden) {
			return nil, false, false, ErrForbidden
		}
		return nil, false, false, err
	}
	if !found {
		return nil, false, false, nil
	}
	raw, decErr := v.DecryptRaw(stored.WorkspaceID, "oauth-pending:"+state, stored.Ciphertext)
	if decErr != nil {
		return nil, consumedFallback, false, ErrInvalidOAuthState
	}
	var decoded oauthPendingState
	unmErr := json.Unmarshal(raw, &decoded)
	ZeroBytes(raw)
	if unmErr != nil {
		return nil, consumedFallback, false, ErrInvalidOAuthState
	}
	if decoded.WorkspaceID != caller.WorkspaceID || (decoded.OwnerUserID != "" && decoded.OwnerUserID != caller.UserID) {
		return nil, consumedFallback, false, ErrForbidden
	}
	if now.After(decoded.ExpiresAt) {
		if !consumedFallback {
			m.deletePendingState(caller, state, now)
		}
		if decoded.Flow == "device_code" {
			return nil, false, false, ErrOAuthExpiredToken
		}
		return nil, false, false, ErrInvalidOAuthState
	}
	return &decoded, consumedFallback, true, nil
}

func (m *OAuthManager) deletePendingState(caller Caller, state string, now time.Time) {
	m.mu.Lock()
	if p, ok := m.pending[state]; ok {
		if p.WorkspaceID == caller.WorkspaceID && (p.OwnerUserID == "" || p.OwnerUserID == caller.UserID) {
			delete(m.pending, state)
		}
	}
	ps := m.pendingStore
	m.mu.Unlock()
	if ps != nil {
		if _, _, err := ps.ConsumePendingOwned(state, caller.WorkspaceID, caller.UserID, now); err != nil {
			return
		}
	}
}

func (m *OAuthManager) consumePendingIfPresent(caller Caller, state string, now time.Time) bool {
	m.mu.Lock()
	if p, ok := m.pending[state]; ok {
		if p.WorkspaceID != caller.WorkspaceID || (p.OwnerUserID != "" && p.OwnerUserID != caller.UserID) {
			m.mu.Unlock()
			return false
		}
		delete(m.pending, state)
		m.mu.Unlock()
		return true
	}
	ps := m.pendingStore
	m.mu.Unlock()
	if ps == nil {
		return false
	}
	_, found, err := ps.ConsumePendingOwned(state, caller.WorkspaceID, caller.UserID, now)
	return err == nil && found
}

// ExchangeCallback completes a PKCE flow using either a pasted callback_url
// (e.g. http://localhost:1455/auth/callback?code=...&state=...) or explicit {state, code}.
func (m *OAuthManager) ExchangeCallback(ctx context.Context, caller Caller, req OAuthExchangeRequest) (*oauthPendingState, CredentialMaterial, error) {
	if !caller.Valid() {
		return nil, CredentialMaterial{}, ErrUnauthenticated
	}
	state := strings.TrimSpace(req.State)
	code := strings.TrimSpace(req.Code)
	rawURL := strings.TrimSpace(req.CallbackURL)
	if rawURL != "" {
		lowerRaw := strings.ToLower(rawURL)
		if strings.HasPrefix(lowerRaw, "http://") || strings.HasPrefix(lowerRaw, "https://") {
			parsed, err := url.Parse(rawURL)
			if err != nil {
				return nil, CredentialMaterial{}, fmt.Errorf("%w: invalid callback_url", ErrInvalidInput)
			}
			q := parsed.Query()
			if oauthErr := strings.TrimSpace(q.Get("error")); oauthErr != "" {
				return nil, CredentialMaterial{}, fmt.Errorf("%w: provider returned oauth error: %s", ErrInvalidInput, oauthErr)
			}
			urlCode := strings.TrimSpace(q.Get("code"))
			urlState := strings.TrimSpace(q.Get("state"))
			if code == "" {
				code = urlCode
			}
			if state == "" {
				state = urlState
			} else if urlState != "" && subtle.ConstantTimeCompare([]byte(state), []byte(urlState)) != 1 {
				return nil, CredentialMaterial{}, ErrInvalidOAuthState
			}
		} else if !strings.Contains(rawURL, "://") && !strings.ContainsAny(rawURL, " \t\r\n") {
			if left, right, hasHash := strings.Cut(rawURL, "#"); hasHash && strings.TrimSpace(left) != "" {
				pastedCode := strings.TrimSpace(left)
				pastedState := strings.TrimSpace(right)
				if code == "" {
					code = pastedCode
				}
				if state == "" {
					state = pastedState
				} else if pastedState != "" && subtle.ConstantTimeCompare([]byte(state), []byte(pastedState)) != 1 {
					return nil, CredentialMaterial{}, ErrInvalidOAuthState
				}
			} else {
				return nil, CredentialMaterial{}, fmt.Errorf("%w: invalid callback_url", ErrInvalidInput)
			}
		} else {
			return nil, CredentialMaterial{}, fmt.Errorf("%w: invalid callback_url", ErrInvalidInput)
		}
	}
	if left, right, hasHash := strings.Cut(code, "#"); hasHash && strings.TrimSpace(left) != "" {
		code = strings.TrimSpace(left)
		codeState := strings.TrimSpace(right)
		if state == "" {
			state = codeState
		} else if codeState != "" && subtle.ConstantTimeCompare([]byte(state), []byte(codeState)) != 1 {
			return nil, CredentialMaterial{}, ErrInvalidOAuthState
		}
	}
	if rawURL == "" && code == "" && state != "" {
		pending, consumedFallback, found, err := m.peekPendingState(caller, state, m.now())
		if err != nil {
			return nil, CredentialMaterial{}, err
		}
		if found && pending.Flow == "device_code" {
			return m.pollDeviceAuthorization(ctx, caller, state, pending, consumedFallback)
		}
		if consumedFallback && found {
			if updErr := m.restorePendingState(pending); updErr != nil {
				return nil, CredentialMaterial{}, updErr
			}
		}
	}
	return m.ConsumeAndExchange(ctx, caller, state, code)
}

// ConsumeAndExchange validates the CSRF state (bound to caller workspace/user), verifies PKCE,
// and exchanges the authorization code at the provider's token endpoint (or polls an RFC 8628 device flow).
func (m *OAuthManager) ConsumeAndExchange(ctx context.Context, caller Caller, state, code string) (*oauthPendingState, CredentialMaterial, error) {
	if !caller.Valid() {
		return nil, CredentialMaterial{}, ErrUnauthenticated
	}
	state = strings.TrimSpace(state)
	code = strings.TrimSpace(code)
	if state == "" {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: state and code are required", ErrInvalidInput)
	}

	now := m.now()
	if code == "" {
		peeked, consumedFallback, found, peekErr := m.peekPendingState(caller, state, now)
		if peekErr != nil {
			return nil, CredentialMaterial{}, peekErr
		}
		if found && peeked.Flow == "device_code" {
			return m.pollDeviceAuthorization(ctx, caller, state, peeked, consumedFallback)
		}
		if consumedFallback && found {
			if updErr := m.restorePendingState(peeked); updErr != nil {
				return nil, CredentialMaterial{}, updErr
			}
		}
		return nil, CredentialMaterial{}, fmt.Errorf("%w: state and code are required", ErrInvalidInput)
	}

	m.mu.Lock()
	m.evictExpiredLocked(now)
	pending, ok := m.pending[state]
	if ok {
		// Verify workspace & exact user ownership before consuming so neither another user nor an admin can hijack a pending flow.
		if pending.WorkspaceID != caller.WorkspaceID || (pending.OwnerUserID != "" && pending.OwnerUserID != caller.UserID) {
			m.mu.Unlock()
			return nil, CredentialMaterial{}, ErrForbidden
		}
		if pending.Flow == "device_code" {
			cp := *pending
			m.mu.Unlock()
			return m.pollDeviceAuthorization(ctx, caller, state, &cp, false)
		}
		delete(m.pending, state)
	}
	ps := m.pendingStore
	v := m.vault
	m.mu.Unlock()

	if !ok && ps != nil && v != nil {
		// Peek before consuming when supported so a device_code session is never
		// destructively consumed even if a request supplies a non-empty code.
		if peeker, canPeek := ps.(pendingPeeker); canPeek {
			storedPeek, peekFound, peekErr := peeker.PeekPendingOwned(state, caller.WorkspaceID, caller.UserID, now)
			if peekErr != nil {
				if errors.Is(peekErr, ErrForbidden) {
					return nil, CredentialMaterial{}, ErrForbidden
				}
				return nil, CredentialMaterial{}, peekErr
			}
			if peekFound {
				raw, decErr := v.DecryptRaw(storedPeek.WorkspaceID, "oauth-pending:"+state, storedPeek.Ciphertext)
				if decErr != nil {
					return nil, CredentialMaterial{}, ErrInvalidOAuthState
				}
				var decoded oauthPendingState
				unmErr := json.Unmarshal(raw, &decoded)
				ZeroBytes(raw)
				if unmErr != nil {
					return nil, CredentialMaterial{}, ErrInvalidOAuthState
				}
				if decoded.WorkspaceID != caller.WorkspaceID || (decoded.OwnerUserID != "" && decoded.OwnerUserID != caller.UserID) {
					return nil, CredentialMaterial{}, ErrForbidden
				}
				if decoded.Flow == "device_code" {
					return m.pollDeviceAuthorization(ctx, caller, state, &decoded, false)
				}
			}
		}
		stored, found, err := ps.ConsumePendingOwned(state, caller.WorkspaceID, caller.UserID, now)
		if err != nil {
			if errors.Is(err, ErrForbidden) {
				return nil, CredentialMaterial{}, ErrForbidden
			}
			return nil, CredentialMaterial{}, err
		}
		if found {
			raw, decErr := v.DecryptRaw(stored.WorkspaceID, "oauth-pending:"+state, stored.Ciphertext)
			if decErr != nil {
				return nil, CredentialMaterial{}, ErrInvalidOAuthState
			}
			var decoded oauthPendingState
			unmErr := json.Unmarshal(raw, &decoded)
			ZeroBytes(raw)
			if unmErr != nil {
				return nil, CredentialMaterial{}, ErrInvalidOAuthState
			}
			if decoded.WorkspaceID != caller.WorkspaceID || (decoded.OwnerUserID != "" && decoded.OwnerUserID != caller.UserID) {
				return nil, CredentialMaterial{}, ErrForbidden
			}
			if decoded.Flow == "device_code" {
				return m.pollDeviceAuthorization(ctx, caller, state, &decoded, true)
			}
			pending = &decoded
			ok = true
		}
	}

	if !ok || now.After(pending.ExpiresAt) {
		return nil, CredentialMaterial{}, ErrInvalidOAuthState
	}
	if !VerifyPKCES256(pending.CodeVerifier, pending.CodeChallenge) {
		return nil, CredentialMaterial{}, ErrInvalidOAuthState
	}

	mat, err := m.exchangeCode(ctx, pending, code)
	if err != nil {
		return nil, CredentialMaterial{}, err
	}
	return pending, mat, nil
}

func (m *OAuthManager) pollDeviceAuthorization(ctx context.Context, caller Caller, state string, pending *oauthPendingState, consumedFallback bool) (*oauthPendingState, CredentialMaterial, error) {
	now := m.now()
	if pending.WorkspaceID != caller.WorkspaceID || (pending.OwnerUserID != "" && pending.OwnerUserID != caller.UserID) {
		return nil, CredentialMaterial{}, ErrForbidden
	}
	if now.After(pending.ExpiresAt) {
		if !consumedFallback {
			m.deletePendingState(caller, state, now)
		}
		return nil, CredentialMaterial{}, ErrOAuthExpiredToken
	}
	if !isSafeOAuthURL(pending.TokenURL) {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: unsafe token_url rejected", ErrOAuthExchangeFailed)
	}
	if pending.Provider != "custom-oidc" {
		spec, ok := m.SpecFor(pending.Provider)
		if !ok || pending.TokenURL != spec.TokenURL {
			return nil, CredentialMaterial{}, fmt.Errorf("%w: token_url does not match pinned provider endpoint", ErrOAuthExchangeFailed)
		}
	}

	form := url.Values{}
	form.Set("grant_type", "urn:ietf:params:oauth:grant-type:device_code")
	form.Set("device_code", pending.DeviceCode)
	form.Set("client_id", pending.ClientID)
	if pending.ClientSecret != "" {
		form.Set("client_secret", pending.ClientSecret)
	}
	if pending.DeviceUsesPKCE && pending.CodeVerifier != "" {
		form.Set("code_verifier", pending.CodeVerifier)
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, pending.TokenURL, strings.NewReader(form.Encode()))
	if err != nil {
		return nil, CredentialMaterial{}, ErrOAuthExchangeFailed
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", "agentcc-gateway/oauth")

	resp, err := m.httpClient.Do(req)
	if err != nil {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: upstream request error", ErrOAuthExchangeFailed)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: unexpected redirect (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return nil, CredentialMaterial{}, ErrOAuthExchangeFailed
	}
	defer ZeroBytes(body)

	var tok oauthTokenResponse
	if err := json.Unmarshal(body, &tok); err != nil {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: invalid token response (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}

	switch tok.Error {
	case "authorization_pending":
		if consumedFallback {
			if updErr := m.restorePendingState(pending); updErr != nil {
				return nil, CredentialMaterial{}, updErr
			}
		}
		return nil, CredentialMaterial{}, &DevicePollPendingError{
			Err:      ErrOAuthAuthorizationPending,
			State:    state,
			Interval: pending.Interval,
		}
	case "slow_down":
		nextInterval := pending.Interval + 5
		if nextInterval > 30 {
			nextInterval = 30
		}
		pending.Interval = nextInterval
		var updErr error
		if consumedFallback {
			updErr = m.restorePendingState(pending)
		} else {
			updErr = m.updatePendingState(pending)
		}
		if updErr != nil {
			return nil, CredentialMaterial{}, updErr
		}
		return nil, CredentialMaterial{}, &DevicePollPendingError{
			Err:      ErrOAuthSlowDown,
			State:    state,
			Interval: nextInterval,
		}
	case "expired_token":
		if !consumedFallback {
			m.deletePendingState(caller, state, now)
		}
		return nil, CredentialMaterial{}, ErrOAuthExpiredToken
	case "access_denied":
		if !consumedFallback {
			m.deletePendingState(caller, state, now)
		}
		return nil, CredentialMaterial{}, ErrOAuthAccessDenied
	}

	if resp.StatusCode < 200 || resp.StatusCode >= 300 || tok.Error != "" {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: status %d (%s)", ErrOAuthExchangeFailed, resp.StatusCode, tok.Error)
	}
	if strings.TrimSpace(tok.AccessToken) == "" {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: empty token returned (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}
	if !consumedFallback && !m.consumePendingIfPresent(caller, state, now) {
		return nil, CredentialMaterial{}, ErrInvalidOAuthState
	}

	tok.keepGrantedScopes(pending)
	resourceURL := normalizeQwenResourceURL(tok.ResourceURL)
	mat := CredentialMaterial{
		AccessToken:  tok.AccessToken,
		RefreshToken: tok.RefreshToken,
		TokenType:    tok.TokenType,
		IDToken:      tok.IDToken,
		ClientID:     pending.ClientID,
		ClientSecret: pending.ClientSecret,
		TokenURL:     pending.TokenURL,
		ResourceURL:  resourceURL,
	}
	if tok.ExpiresIn > 0 {
		exp := m.now().Add(time.Duration(tok.ExpiresIn) * time.Second)
		mat.ExpiresAt = &exp
	}
	return pending, mat, nil
}

func (m *OAuthManager) exchangeCode(ctx context.Context, p *oauthPendingState, code string) (CredentialMaterial, error) {
	if !isSafeOAuthURL(p.TokenURL) {
		return CredentialMaterial{}, fmt.Errorf("%w: unsafe token_url rejected", ErrOAuthExchangeFailed)
	}
	// Defense-in-depth: never send a built-in provider's client_secret to a non-pinned token_url.
	if p.Provider != "custom-oidc" {
		spec, ok := m.SpecFor(p.Provider)
		if !ok || p.TokenURL != spec.TokenURL {
			return CredentialMaterial{}, fmt.Errorf("%w: token_url does not match pinned provider endpoint", ErrOAuthExchangeFailed)
		}
	}
	var req *http.Request
	var err error
	if p.Provider == "openrouter-oauth" {
		bodyMap := map[string]string{
			"code":                  code,
			"code_verifier":         p.CodeVerifier,
			"code_challenge_method": "S256",
		}
		raw, _ := json.Marshal(bodyMap)
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, p.TokenURL, strings.NewReader(string(raw)))
		if err != nil {
			return CredentialMaterial{}, ErrOAuthExchangeFailed
		}
		req.Header.Set("Content-Type", "application/json")
	} else if p.Provider == "anthropic-oauth" {
		bodyMap := map[string]string{
			"grant_type":    "authorization_code",
			"code":          code,
			"state":         p.State,
			"client_id":     p.ClientID,
			"code_verifier": p.CodeVerifier,
		}
		if p.RedirectURI != "" {
			bodyMap["redirect_uri"] = p.RedirectURI
		}
		if p.ClientSecret != "" {
			bodyMap["client_secret"] = p.ClientSecret
		}
		raw, marshalErr := json.Marshal(bodyMap)
		if marshalErr != nil {
			return CredentialMaterial{}, ErrOAuthExchangeFailed
		}
		defer ZeroBytes(raw)
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, p.TokenURL, bytes.NewReader(raw))
		if err != nil {
			return CredentialMaterial{}, ErrOAuthExchangeFailed
		}
		req.Header.Set("Content-Type", "application/json")
	} else {
		form := url.Values{}
		form.Set("grant_type", "authorization_code")
		form.Set("code", code)
		form.Set("code_verifier", p.CodeVerifier)
		if p.RedirectURI != "" {
			form.Set("redirect_uri", p.RedirectURI)
		}
		if p.ClientID != "" {
			form.Set("client_id", p.ClientID)
		}
		if p.ClientSecret != "" {
			form.Set("client_secret", p.ClientSecret)
		}
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, p.TokenURL, strings.NewReader(form.Encode()))
		if err != nil {
			return CredentialMaterial{}, ErrOAuthExchangeFailed
		}
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	}
	req.Header.Set("Accept", "application/json")

	resp, err := m.httpClient.Do(req)
	if err != nil {
		return CredentialMaterial{}, fmt.Errorf("%w: upstream request error", ErrOAuthExchangeFailed)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		return CredentialMaterial{}, fmt.Errorf("%w: unexpected redirect (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return CredentialMaterial{}, ErrOAuthExchangeFailed
	}
	defer ZeroBytes(body)

	var tok oauthTokenResponse
	if err := json.Unmarshal(body, &tok); err != nil {
		return CredentialMaterial{}, fmt.Errorf("%w: invalid token response (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 || tok.Error != "" {
		return CredentialMaterial{}, fmt.Errorf("%w: status %d (%s)", ErrOAuthExchangeFailed, resp.StatusCode, tok.Error)
	}

	tok.keepGrantedScopes(p)
	resourceURL := strings.TrimSpace(tok.ResourceURL)
	if resourceURL != "" && !isAllowedQwenResourceURL(resourceURL) {
		resourceURL = ""
	}
	mat := CredentialMaterial{
		AccessToken:  tok.AccessToken,
		RefreshToken: tok.RefreshToken,
		TokenType:    tok.TokenType,
		IDToken:      tok.IDToken,
		ClientID:     p.ClientID,
		ClientSecret: p.ClientSecret,
		TokenURL:     p.TokenURL,
		ResourceURL:  resourceURL,
	}
	if mat.AccessToken == "" && tok.Key != "" {
		mat.APIKey = tok.Key
	}
	if mat.ActiveSecret() == "" {
		return CredentialMaterial{}, fmt.Errorf("%w: empty token returned (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}
	if tok.ExpiresIn > 0 {
		exp := m.now().Add(time.Duration(tok.ExpiresIn) * time.Second)
		mat.ExpiresAt = &exp
	}
	if p.Provider == "openai-codex" {
		claims := ExtractOpenAICodexClaims(tok.IDToken, tok.AccessToken)
		mat.ChatGPTAccountID = claims.ChatGPTAccountID
		mat.PlanType = claims.PlanType
		mat.Email = claims.Email
	}
	return mat, nil
}

// ExtractOpenAICodexClaims decodes unverified JWT payload claims from id_token / access_token
// strictly for non-authoritative account display metadata (email, plan_type) and OpenAI's
// ChatGPT-Account-Id routing header. Claims are NEVER trusted for authentication or RBAC.
func ExtractOpenAICodexClaims(idToken, accessToken string) OpenAICodexClaims {
	var out OpenAICodexClaims
	for _, rawJWT := range []string{idToken, accessToken} {
		payload := decodeJWTPayloadUnverified(rawJWT)
		if payload == nil {
			continue
		}
		if out.Email == "" {
			if email, ok := payload["email"].(string); ok {
				out.Email = strings.TrimSpace(email)
			}
		}
		if authObj, ok := payload["https://api.openai.com/auth"].(map[string]any); ok {
			if out.ChatGPTAccountID == "" {
				if acctID, ok := authObj["chatgpt_account_id"].(string); ok {
					out.ChatGPTAccountID = strings.TrimSpace(acctID)
				}
			}
			if out.PlanType == "" {
				if plan, ok := authObj["chatgpt_plan_type"].(string); ok {
					out.PlanType = strings.TrimSpace(plan)
				}
			}
		}
	}
	return out
}

func decodeJWTPayloadUnverified(tok string) map[string]any {
	tok = strings.TrimSpace(tok)
	if tok == "" {
		return nil
	}
	parts := strings.Split(tok, ".")
	if len(parts) < 2 || parts[1] == "" {
		return nil
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		// Fall back to standard URL encoding with padding if present.
		raw, err = base64.URLEncoding.DecodeString(parts[1])
		if err != nil {
			return nil
		}
	}
	var claims map[string]any
	if err := json.Unmarshal(raw, &claims); err != nil {
		return nil
	}
	return claims
}

// EnsureFreshToken refreshes an OAuth2 credential if it is within defaultRefreshBuffer of expiring.
// Concurrent callers for the same accountID share a single in-flight refresh (single-flight).
func (m *OAuthManager) EnsureFreshToken(ctx context.Context, accountID string, mat CredentialMaterial, persist func(CredentialMaterial) error) (CredentialMaterial, error) {
	if mat.RefreshToken == "" || mat.TokenURL == "" || mat.ExpiresAt == nil {
		return mat, nil
	}
	if m.now().Add(defaultRefreshBuffer).Before(*mat.ExpiresAt) {
		return mat, nil
	}
	return m.ForceRefreshToken(ctx, accountID, mat, persist)
}

// EnsureFreshTokenLatest re-reads the latest stored credential inside the single-flight guard
// before issuing an outbound refresh, preventing reuse of already-rotated refresh tokens and
// applying failure backoff so broken accounts are not hammered on every request.
func (m *OAuthManager) EnsureFreshTokenLatest(
	ctx context.Context,
	accountID string,
	loadLatest func() (CredentialMaterial, error),
	persist func(CredentialMaterial) error,
) (CredentialMaterial, error) {
	return m.refreshWithLoader(ctx, accountID, false, loadLatest, persist)
}

// ForceRefreshTokenLatest immediately refreshes an OAuth2 credential after re-reading the latest
// stored credential under single-flight deduplication, ignoring failure backoff.
func (m *OAuthManager) ForceRefreshTokenLatest(
	ctx context.Context,
	accountID string,
	loadLatest func() (CredentialMaterial, error),
	persist func(CredentialMaterial) error,
) (CredentialMaterial, error) {
	return m.refreshWithLoader(ctx, accountID, true, loadLatest, persist)
}

// ForceRefreshToken immediately refreshes an OAuth2 credential using single-flight deduplication.
func (m *OAuthManager) ForceRefreshToken(ctx context.Context, accountID string, mat CredentialMaterial, persist func(CredentialMaterial) error) (CredentialMaterial, error) {
	return m.refreshWithLoader(ctx, accountID, true, func() (CredentialMaterial, error) {
		return mat, nil
	}, persist)
}

const defaultRefreshFailureBackoff = 30 * time.Second

func (m *OAuthManager) refreshWithLoader(
	ctx context.Context,
	accountID string,
	force bool,
	loadLatest func() (CredentialMaterial, error),
	persist func(CredentialMaterial) error,
) (CredentialMaterial, error) {
	models.LeaveBodyLine(ctx) // the token endpoint can be slow
	m.refreshMu.Lock()
	if call, inFlight := m.refreshGroup[accountID]; inFlight {
		m.refreshMu.Unlock()
		select {
		case <-call.done:
			return call.mat, call.err
		case <-ctx.Done():
			return CredentialMaterial{}, ctx.Err()
		}
	}
	if !force {
		if until, ok := m.refreshBackoff[accountID]; ok && m.now().Before(until) {
			m.refreshMu.Unlock()
			return CredentialMaterial{}, fmt.Errorf("%w: refresh in backoff", ErrOAuthExchangeFailed)
		}
	}
	call := &refreshCall{done: make(chan struct{})}
	m.refreshGroup[accountID] = call
	m.refreshMu.Unlock()

	defer func() {
		m.refreshMu.Lock()
		delete(m.refreshGroup, accountID)
		m.refreshMu.Unlock()
		close(call.done)
	}()

	mat, err := loadLatest()
	if err != nil {
		call.err = err
		return CredentialMaterial{}, err
	}
	if !force && mat.ExpiresAt != nil && m.now().Add(defaultRefreshBuffer).Before(*mat.ExpiresAt) {
		// Another request already refreshed and persisted fresh tokens before we acquired the slot.
		call.mat = mat
		return mat, nil
	}
	if mat.RefreshToken == "" || mat.TokenURL == "" {
		err := fmt.Errorf("%w: account has no refresh_token or token_url configured", ErrInvalidInput)
		call.err = err
		return CredentialMaterial{}, err
	}

	// Detach from caller cancellation so a disconnecting client cannot abort saving rotated refresh tokens.
	refreshCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer cancel()

	refreshed, err := m.refreshToken(refreshCtx, mat)
	if err != nil {
		m.refreshMu.Lock()
		m.refreshBackoff[accountID] = m.now().Add(defaultRefreshFailureBackoff)
		m.refreshMu.Unlock()
		call.err = err
		return CredentialMaterial{}, err
	}
	if persist != nil {
		if err := persist(refreshed); err != nil {
			call.err = err
			return CredentialMaterial{}, err
		}
	}
	m.refreshMu.Lock()
	delete(m.refreshBackoff, accountID)
	m.refreshMu.Unlock()
	call.mat = refreshed
	return refreshed, nil
}

func (m *OAuthManager) refreshToken(ctx context.Context, mat CredentialMaterial) (CredentialMaterial, error) {
	if !isSafeOAuthURL(mat.TokenURL) {
		return CredentialMaterial{}, fmt.Errorf("%w: unsafe refresh token_url rejected", ErrOAuthExchangeFailed)
	}
	clientID := strings.TrimSpace(mat.ClientID)
	if clientID == "" {
		switch mat.TokenURL {
		case OpenAICodexTokenURL:
			clientID = OpenAICodexClientID()
		case AnthropicOAuthTokenURL, "https://console.anthropic.com/v1/oauth/token":
			clientID = AnthropicOAuthClientID()
		case XAIOAuthTokenURL:
			clientID = XAIOAuthClientID()
		case KimiOAuthTokenURL:
			clientID = KimiOAuthClientID()
		case QwenOAuthTokenURL:
			clientID = QwenOAuthClientID()
		case GitHubOAuthTokenURL:
			clientID = GitHubOAuthClientID()
		}
	}
	var req *http.Request
	var err error
	if isAnthropicOAuthTokenURL(mat.TokenURL) {
		bodyMap := map[string]string{
			"grant_type":    "refresh_token",
			"refresh_token": mat.RefreshToken,
		}
		if clientID != "" {
			bodyMap["client_id"] = clientID
		}
		bodyMap["scope"] = "user:profile user:inference user:sessions:claude_code user:mcp_servers user:file_upload"
		if mat.ClientSecret != "" {
			bodyMap["client_secret"] = mat.ClientSecret
		}
		raw, marshalErr := json.Marshal(bodyMap)
		if marshalErr != nil {
			return CredentialMaterial{}, ErrOAuthExchangeFailed
		}
		defer ZeroBytes(raw)
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, mat.TokenURL, bytes.NewReader(raw))
		if err != nil {
			return CredentialMaterial{}, ErrOAuthExchangeFailed
		}
		req.Header.Set("Content-Type", "application/json")
	} else {
		form := url.Values{}
		form.Set("grant_type", "refresh_token")
		form.Set("refresh_token", mat.RefreshToken)
		if clientID != "" {
			form.Set("client_id", clientID)
		}
		if mat.ClientSecret != "" {
			form.Set("client_secret", mat.ClientSecret)
		}
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, mat.TokenURL, strings.NewReader(form.Encode()))
		if err != nil {
			return CredentialMaterial{}, ErrOAuthExchangeFailed
		}
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	}
	req.Header.Set("Accept", "application/json")

	resp, err := m.httpClient.Do(req)
	if err != nil {
		return CredentialMaterial{}, fmt.Errorf("%w: refresh request failed", ErrOAuthExchangeFailed)
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusTemporaryRedirect || resp.StatusCode == http.StatusPermanentRedirect {
		loc := strings.TrimSpace(resp.Header.Get("Location"))
		from, ferr := url.Parse(mat.TokenURL)
		to, terr := url.Parse(loc)
		allowedMigration := strings.EqualFold(from.Hostname(), "console.anthropic.com") && strings.EqualFold(to.Hostname(), "platform.claude.com")
		if ferr != nil || terr != nil || from.Hostname() == "" || !allowedMigration || !isSafeOAuthURL(loc) {
			return CredentialMaterial{}, fmt.Errorf("%w: unsafe refresh redirect", ErrOAuthExchangeFailed)
		}
		resp.Body.Close()
		req2 := req.Clone(ctx)
		req2.URL = to
		req2.Host = to.Host
		if req.GetBody != nil {
			if body, berr := req.GetBody(); berr == nil {
				req2.Body = body
			}
		}
		resp, err = m.httpClient.Do(req2)
		if err != nil {
			return CredentialMaterial{}, fmt.Errorf("%w: refresh redirect failed", ErrOAuthExchangeFailed)
		}
		defer resp.Body.Close()
	}
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		return CredentialMaterial{}, fmt.Errorf("%w: unexpected refresh redirect (status %d)", ErrOAuthExchangeFailed, resp.StatusCode)
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return CredentialMaterial{}, ErrOAuthExchangeFailed
	}
	defer ZeroBytes(body)

	var tok oauthTokenResponse
	if err := json.Unmarshal(body, &tok); err != nil || resp.StatusCode < 200 || resp.StatusCode >= 300 || tok.AccessToken == "" {
		detail := strings.TrimSpace(tok.Error)
		desc := strings.TrimSpace(tok.ErrorDesc)
		if detail == "" || desc == "" {
			var rawDetail struct {
				Error       string `json:"error"`
				Description string `json:"error_description"`
			}
			_ = json.Unmarshal(body, &rawDetail)
			if detail == "" {
				detail = strings.TrimSpace(rawDetail.Error)
			}
			if desc == "" {
				desc = strings.TrimSpace(rawDetail.Description)
			}
		}
		if detail != "" && desc != "" && !strings.Contains(detail, desc) {
			detail += ": " + desc
		} else if detail == "" {
			detail = desc
		}
		return CredentialMaterial{}, fmt.Errorf("%w: refresh status %d (%s)", ErrOAuthExchangeFailed, resp.StatusCode, detail)
	}

	updated := mat
	updated.AccessToken = tok.AccessToken
	if tok.RefreshToken != "" {
		updated.RefreshToken = tok.RefreshToken
	}
	if tok.TokenType != "" {
		updated.TokenType = tok.TokenType
	}
	if tok.IDToken != "" {
		updated.IDToken = tok.IDToken
	}
	if resURL := strings.TrimSpace(tok.ResourceURL); resURL != "" && isAllowedQwenResourceURL(resURL) {
		updated.ResourceURL = resURL
	}
	if tok.ExpiresIn > 0 {
		exp := m.now().Add(time.Duration(tok.ExpiresIn) * time.Second)
		updated.ExpiresAt = &exp
	}
	if mat.TokenURL != AnthropicOAuthTokenURL && (updated.ChatGPTAccountID == "" || updated.Email == "" || updated.PlanType == "") {
		claims := ExtractOpenAICodexClaims(updated.IDToken, updated.AccessToken)
		if updated.ChatGPTAccountID == "" {
			updated.ChatGPTAccountID = claims.ChatGPTAccountID
		}
		if updated.PlanType == "" {
			updated.PlanType = claims.PlanType
		}
		if updated.Email == "" {
			updated.Email = claims.Email
		}
	}
	return updated, nil
}

func (m *OAuthManager) evictExpiredLocked(now time.Time) {
	for k, v := range m.pending {
		if now.After(v.ExpiresAt) {
			delete(m.pending, k)
		}
	}
}

func isAnthropicOAuthTokenURL(raw string) bool {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil {
		return false
	}
	return strings.EqualFold(u.Path, "/v1/oauth/token") && (strings.EqualFold(u.Hostname(), "platform.claude.com") || strings.EqualFold(u.Hostname(), "console.anthropic.com"))
}
