package accountpool

import (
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
)

const (
	defaultStateTTL      = 10 * time.Minute
	defaultRefreshBuffer = 2 * time.Minute

	// Bounds on in-memory OAuth pending states to prevent cross-tenant heap exhaustion (F5).
	DefaultMaxPendingPerUser      = 10
	DefaultMaxPendingPerWorkspace = 50
	DefaultMaxPendingGlobal       = 2000

	// Official OpenAI Codex OAuth2 endpoints.
	OpenAICodexAuthURL            = "https://auth.openai.com/oauth/authorize"
	OpenAICodexTokenURL           = "https://auth.openai.com/oauth/token"
	OpenAICodexDefaultRedirectURI = "http://localhost:1455/auth/callback"
)

// OpenAICodexClientID returns the configured OpenAI Codex OAuth client_id
// from AGENTCC_OPENAI_CODEX_CLIENT_ID, or empty string when unset so OAuth
// start and exchange fail cleanly with ErrOAuthClientNotConfigured.
func OpenAICodexClientID() string {
	return strings.TrimSpace(os.Getenv("AGENTCC_OPENAI_CODEX_CLIENT_ID"))
}

func isCodexOAuthTarget(provider, oauthProvider string) bool {
	if IsExplicitCodexProvider(provider, oauthProvider) {
		return true
	}
	return NormalizeOAuthProviderID(provider) == "openai-codex" ||
		NormalizeOAuthProviderID(oauthProvider) == "openai-codex"
}

// OAuthProviderSpec defines a documented official OAuth2 / OIDC provider configuration.
type OAuthProviderSpec struct {
	ID                 string   `json:"id"`
	DisplayName        string   `json:"display_name"`
	TargetProvider     string   `json:"target_provider"`
	AuthURL            string   `json:"auth_url"`
	TokenURL           string   `json:"token_url"`
	DeviceAuthURL      string   `json:"device_auth_url,omitempty"`
	DefaultClientID    string   `json:"default_client_id,omitempty"`
	DefaultRedirectURI string   `json:"default_redirect_uri,omitempty"`
	DefaultScopes      []string `json:"default_scopes"`
	SupportsPKCE       bool     `json:"supports_pkce"`
	SupportsDevice     bool     `json:"supports_device"`
}

// BuiltinOAuthProviders returns the documented official OAuth2 provider registry.
func BuiltinOAuthProviders() map[string]OAuthProviderSpec {
	return map[string]OAuthProviderSpec{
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
			DefaultScopes:  []string{"openid", "email", "https://www.googleapis.com/auth/cloud-platform"},
			SupportsPKCE:   true,
			SupportsDevice: true,
		},
		"github-models": {
			ID:             "github-models",
			DisplayName:    "GitHub Models OAuth2",
			TargetProvider: "github-models",
			AuthURL:        "https://github.com/login/oauth/authorize",
			TokenURL:       "https://github.com/login/oauth/access_token",
			DeviceAuthURL:  "https://github.com/login/device/code",
			DefaultScopes:  []string{"read:user", "models:read"},
			SupportsPKCE:   true,
			SupportsDevice: true,
		},
		"xai-oauth": {
			ID:             "xai-oauth",
			DisplayName:    "xAI Grok OAuth2",
			TargetProvider: "xai",
			AuthURL:        "https://accounts.x.ai/oauth2/authorize",
			TokenURL:       "https://accounts.x.ai/oauth2/token",
			DefaultScopes:  []string{"openid", "profile", "offline_access"},
			SupportsPKCE:   true,
			SupportsDevice: false,
		},
		"kimi-oauth": {
			ID:             "kimi-oauth",
			DisplayName:    "Kimi / Moonshot OAuth2",
			TargetProvider: "kimi",
			AuthURL:        "https://platform.moonshot.ai/oauth/authorize",
			TokenURL:       "https://platform.moonshot.ai/oauth/token",
			DefaultScopes:  []string{"openid", "offline_access"},
			SupportsPKCE:   true,
			SupportsDevice: false,
		},
		"devin-oauth": {
			ID:             "devin-oauth",
			DisplayName:    "Devin / Cognition OAuth2",
			TargetProvider: "devin",
			AuthURL:        "https://app.devin.ai/oauth/authorize",
			TokenURL:       "https://app.devin.ai/oauth/token",
			DefaultScopes:  []string{"openid", "profile", "offline_access"},
			SupportsPKCE:   true,
			SupportsDevice: false,
		},
		"meta-oauth": {
			ID:             "meta-oauth",
			DisplayName:    "Meta Llama OAuth2",
			TargetProvider: "meta",
			AuthURL:        "https://llama.developer.meta.com/oauth/authorize",
			TokenURL:       "https://llama.developer.meta.com/oauth/token",
			DefaultScopes:  []string{"openid", "offline_access"},
			SupportsPKCE:   true,
			SupportsDevice: false,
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
			ID:             "qwen-oauth",
			DisplayName:    "Qwen / Alibaba Cloud OAuth2",
			TargetProvider: "qwen",
			AuthURL:        "https://chat.qwen.ai/api/v1/oauth2/authorize",
			TokenURL:       "https://chat.qwen.ai/api/v1/oauth2/token",
			DeviceAuthURL:  "https://chat.qwen.ai/api/v1/oauth2/device/code",
			DefaultScopes:  []string{"openid", "profile", "email", "model.completion"},
			SupportsPKCE:   true,
			SupportsDevice: true,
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

// NormalizeOAuthProviderID maps short provider IDs (e.g. "openai", "google") to their OAuth spec ID.
func NormalizeOAuthProviderID(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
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
	case "devin", "cognition":
		return "devin-oauth"
	case "meta", "llama":
		return "meta-oauth"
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
	Provider       string   `json:"provider"`
	OAuthProvider  string   `json:"oauth_provider,omitempty"`
	Label          string   `json:"label,omitempty"`
	Scope          Scope    `json:"scope,omitempty"`
	SimplifiedFlow bool     `json:"simplified_flow,omitempty"`
	ClientID       string   `json:"client_id,omitempty"`
	ClientSecret   string   `json:"client_secret,omitempty"`
	RedirectURI    string   `json:"redirect_uri,omitempty"`
	AuthURL        string   `json:"auth_url,omitempty"`
	TokenURL       string   `json:"token_url,omitempty"`
	Scopes         []string `json:"scopes,omitempty"`
	Models         []string `json:"models,omitempty"`
	Priority       int      `json:"priority,omitempty"`
	Weight         int      `json:"weight,omitempty"`
	DailyTokenCap  int64    `json:"daily_token_cap,omitempty"`
	MonthlyUSDCap  float64  `json:"monthly_usd_cap,omitempty"`
	Strategy       Strategy `json:"strategy,omitempty"`
	Flow           string   `json:"flow,omitempty"` // "pkce" (default) or "device_code"
}

// OAuthStartResponse returns the authorization URL, CSRF state, and PKCE S256 challenge.
type OAuthStartResponse struct {
	Provider            string    `json:"provider"`
	Flow                string    `json:"flow"`
	AuthorizationURL    string    `json:"authorization_url"`
	RedirectURI         string    `json:"redirect_uri,omitempty"`
	NeedsManualCallback bool      `json:"needs_manual_callback,omitempty"`
	State               string    `json:"state"`
	CodeChallenge       string    `json:"code_challenge"`
	CodeChallengeMethod string    `json:"code_challenge_method"`
	ExpiresAt           time.Time `json:"expires_at"`
	Scopes              []string  `json:"scopes"`
}

// OAuthExchangeRequest completes a PKCE flow via pasted callback_url or explicit state + code.
type OAuthExchangeRequest struct {
	Provider      string `json:"provider,omitempty"`
	OAuthProvider string `json:"oauth_provider,omitempty"`
	Scope         Scope  `json:"scope,omitempty"`
	State         string `json:"state,omitempty"`
	Code          string `json:"code,omitempty"`
	CallbackURL   string `json:"callback_url,omitempty"`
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
}

type oauthPendingState struct {
	State         string
	CodeVerifier  string
	CodeChallenge string
	WorkspaceID   string
	OwnerUserID   string
	Provider      string
	TargetProv    string
	Label         string
	Scope         Scope
	ClientID      string
	ClientSecret  string
	RedirectURI   string
	TokenURL      string
	Scopes        []string
	Models        []string
	Priority      int
	Weight        int
	DailyTokenCap int64
	MonthlyUSDCap float64
	Strategy      Strategy
	ExpiresAt     time.Time
}

type oauthTokenResponse struct {
	AccessToken  string `json:"access_token"`
	RefreshToken string `json:"refresh_token"`
	TokenType    string `json:"token_type"`
	IDToken      string `json:"id_token"`
	ExpiresIn    int64  `json:"expires_in"`
	Key          string `json:"key"` // OpenRouter PKCE returns "key"
	Error        string `json:"error"`
	ErrorDesc    string `json:"error_description"`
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

// StartAuthorization creates a PKCE S256 authorization URL and stores a 10-minute CSRF state bound to caller.
func (m *OAuthManager) StartAuthorization(caller Caller, req OAuthStartRequest) (*OAuthStartResponse, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	if IsDisallowedOAuthProvider(req.Provider) || IsDisallowedOAuthProvider(req.OAuthProvider) {
		return nil, fmt.Errorf("%w: Anthropic subscription OAuth is not supported; configure an Anthropic API key in Gateway Providers", ErrUnsupportedProvider)
	}
	provKey := NormalizeOAuthProviderID(req.Provider)
	if provKey == "" && strings.TrimSpace(req.OAuthProvider) != "" {
		provKey = NormalizeOAuthProviderID(req.OAuthProvider)
	}
	if IsDisallowedOAuthProvider(provKey) {
		return nil, fmt.Errorf("%w: Anthropic subscription OAuth is not supported; configure an Anthropic API key in Gateway Providers", ErrUnsupportedProvider)
	}
	isCodex := isCodexOAuthTarget(req.Provider, req.OAuthProvider)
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
	if !isSafeOAuthURL(authURL) || !isSafeOAuthURL(tokenURL) {
		return nil, fmt.Errorf("%w: oauth urls must use https and a public host", ErrInvalidInput)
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
	needsManualCallback := false

	scope, err := NormalizeScope(req.Scope)
	if err != nil {
		return nil, err
	}
	if isCodex && scope != ScopePersonal {
		return nil, fmt.Errorf("%w: ChatGPT/Codex subscriptions are restricted to personal scope", ErrInvalidInput)
	}
	if scope == ScopeWorkspacePool && !caller.IsAdmin {
		return nil, ErrForbidden
	}
	if isCodex && !CodexSubscriptionEnabled() {
		return nil, fmt.Errorf("%w: OpenAI Codex subscription OAuth is disabled (set AGENTCC_CODEX_SUBSCRIPTION_ENABLED=true to enable)", ErrUnsupportedProvider)
	}

	if provKey == "openai-codex" {
		defaultCodexClientID := OpenAICodexClientID()
		if clientID == "" {
			clientID = defaultCodexClientID
		}
		if clientID == "" {
			return nil, fmt.Errorf("%w: %s", ErrOAuthClientNotConfigured, provKey)
		}
		isOfficialCodexPublic := defaultCodexClientID != "" && clientID == defaultCodexClientID && clientSecret == ""
		if isOfficialCodexPublic && redirectURI == "" {
			redirectURI = OpenAICodexDefaultRedirectURI
		}
		if redirectURI == OpenAICodexDefaultRedirectURI && isOfficialCodexPublic {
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

	verifier, challenge, err := GeneratePKCES256()
	if err != nil {
		return nil, err
	}
	state, err := generateOAuthState()
	if err != nil {
		return nil, err
	}

	scopes := req.Scopes
	if len(scopes) == 0 {
		scopes = append([]string(nil), spec.DefaultScopes...)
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
			if req.SimplifiedFlow {
				q.Set("codex_cli_simplified_flow", "true")
			}
			q.Set("originator", DefaultCodexOriginator)
		}
	}
	u.RawQuery = q.Encode()

	now := m.now()
	expiresAt := now.Add(m.stateTTL)
	label := strings.TrimSpace(req.Label)
	if label == "" {
		label = spec.DisplayName
	}

	pending := &oauthPendingState{
		State:         state,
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

	m.mu.Lock()
	m.evictExpiredLocked(now)
	ps := m.pendingStore
	v := m.vault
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
	if ps != nil {
		g, w, uCount := ps.CountPending(caller.WorkspaceID, caller.UserID, now)
		globalCount += g
		wsCount += w
		userCount += uCount
	}
	if m.maxPendingGlobal > 0 && globalCount >= m.maxPendingGlobal {
		m.mu.Unlock()
		return nil, fmt.Errorf("%w: global pending OAuth state limit reached (%d)", ErrQuotaExceeded, m.maxPendingGlobal)
	}
	if m.maxPendingPerWorkspace > 0 && wsCount >= m.maxPendingPerWorkspace {
		m.mu.Unlock()
		return nil, fmt.Errorf("%w: workspace pending OAuth state limit reached (%d)", ErrQuotaExceeded, m.maxPendingPerWorkspace)
	}
	if m.maxPendingPerUser > 0 && userCount >= m.maxPendingPerUser {
		m.mu.Unlock()
		return nil, fmt.Errorf("%w: user pending OAuth state limit reached (%d)", ErrQuotaExceeded, m.maxPendingPerUser)
	}
	if ps != nil && v != nil {
		raw, err := json.Marshal(pending)
		if err != nil {
			m.mu.Unlock()
			return nil, fmt.Errorf("marshaling pending oauth state: %w", err)
		}
		ct, err := v.EncryptRaw(caller.WorkspaceID, "oauth-pending:"+state, raw)
		ZeroBytes(raw)
		if err != nil {
			m.mu.Unlock()
			return nil, err
		}
		if err := ps.PutPending(StoredPendingOAuth{
			State:       state,
			WorkspaceID: caller.WorkspaceID,
			OwnerUserID: caller.UserID,
			Ciphertext:  ct,
			ExpiresAt:   expiresAt,
		}); err != nil {
			m.mu.Unlock()
			return nil, err
		}
	} else {
		m.pending[state] = pending
	}
	m.mu.Unlock()

	flow := strings.TrimSpace(req.Flow)
	if flow == "" {
		flow = "pkce"
	}
	return &OAuthStartResponse{
		Provider:            provKey,
		Flow:                flow,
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

// ExchangeCallback completes a PKCE flow using either a pasted callback_url
// (e.g. http://localhost:1455/auth/callback?code=...&state=...) or explicit {state, code}.
func (m *OAuthManager) ExchangeCallback(ctx context.Context, caller Caller, req OAuthExchangeRequest) (*oauthPendingState, CredentialMaterial, error) {
	if !caller.Valid() {
		return nil, CredentialMaterial{}, ErrUnauthenticated
	}
	if IsDisallowedOAuthProvider(req.Provider) || IsDisallowedOAuthProvider(req.OAuthProvider) {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: Anthropic subscription OAuth is not supported; configure an Anthropic API key in Gateway Providers", ErrUnsupportedProvider)
	}
	isCodexReq := (strings.TrimSpace(req.Provider) != "" || strings.TrimSpace(req.OAuthProvider) != "") &&
		isCodexOAuthTarget(req.Provider, req.OAuthProvider)
	if req.Scope != "" {
		scope, err := NormalizeScope(req.Scope)
		if err != nil {
			return nil, CredentialMaterial{}, err
		}
		if isCodexReq && scope != ScopePersonal {
			return nil, CredentialMaterial{}, fmt.Errorf("%w: ChatGPT/Codex subscriptions are restricted to personal scope", ErrInvalidInput)
		}
	}
	if isCodexReq && !CodexSubscriptionEnabled() {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: OpenAI Codex subscription OAuth is disabled (set AGENTCC_CODEX_SUBSCRIPTION_ENABLED=true to enable)", ErrUnsupportedProvider)
	}
	state := strings.TrimSpace(req.State)
	code := strings.TrimSpace(req.Code)
	rawURL := strings.TrimSpace(req.CallbackURL)
	if rawURL != "" {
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
	}
	return m.ConsumeAndExchange(ctx, caller, state, code)
}

// ConsumeAndExchange validates the CSRF state (bound to caller workspace/user), verifies PKCE,
// and exchanges the authorization code at the provider's token endpoint.
func (m *OAuthManager) ConsumeAndExchange(ctx context.Context, caller Caller, state, code string) (*oauthPendingState, CredentialMaterial, error) {
	if !caller.Valid() {
		return nil, CredentialMaterial{}, ErrUnauthenticated
	}
	state = strings.TrimSpace(state)
	code = strings.TrimSpace(code)
	if state == "" || code == "" {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: state and code are required", ErrInvalidInput)
	}

	now := m.now()
	m.mu.Lock()
	m.evictExpiredLocked(now)
	pending, ok := m.pending[state]
	if ok {
		// Verify workspace & exact user ownership before consuming so neither another user nor an admin can hijack a pending flow.
		if pending.WorkspaceID != caller.WorkspaceID || (pending.OwnerUserID != "" && pending.OwnerUserID != caller.UserID) {
			m.mu.Unlock()
			return nil, CredentialMaterial{}, ErrForbidden
		}
		delete(m.pending, state)
	}
	ps := m.pendingStore
	v := m.vault
	m.mu.Unlock()

	if !ok && ps != nil && v != nil {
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
			pending = &decoded
			ok = true
		}
	}

	if !ok || now.After(pending.ExpiresAt) {
		return nil, CredentialMaterial{}, ErrInvalidOAuthState
	}
	if IsDisallowedOAuthProvider(pending.Provider) {
		return nil, CredentialMaterial{}, fmt.Errorf("%w: Anthropic subscription OAuth is not supported; configure an Anthropic API key in Gateway Providers", ErrUnsupportedProvider)
	}
	if IsExplicitCodexProvider(pending.TargetProv, pending.Provider) || pending.Provider == "openai-codex" {
		if pending.Scope != ScopePersonal {
			return nil, CredentialMaterial{}, fmt.Errorf("%w: ChatGPT/Codex subscriptions are restricted to personal scope", ErrInvalidInput)
		}
		if !CodexSubscriptionEnabled() {
			return nil, CredentialMaterial{}, fmt.Errorf("%w: OpenAI Codex subscription OAuth is disabled (set AGENTCC_CODEX_SUBSCRIPTION_ENABLED=true to enable)", ErrUnsupportedProvider)
		}
		if strings.TrimSpace(pending.ClientID) == "" && OpenAICodexClientID() == "" {
			return nil, CredentialMaterial{}, fmt.Errorf("%w: %s", ErrOAuthClientNotConfigured, pending.Provider)
		}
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
	} else {
		form := url.Values{}
		form.Set("grant_type", "authorization_code")
		form.Set("code", code)
		form.Set("code_verifier", p.CodeVerifier)
		if p.RedirectURI != "" {
			form.Set("redirect_uri", p.RedirectURI)
		}
		clientID := strings.TrimSpace(p.ClientID)
		if clientID == "" && (p.Provider == "openai-codex" || IsExplicitCodexProvider(p.TargetProv, p.Provider)) {
			clientID = OpenAICodexClientID()
			if clientID == "" {
				return CredentialMaterial{}, fmt.Errorf("%w: %s", ErrOAuthClientNotConfigured, p.Provider)
			}
		}
		if clientID != "" {
			form.Set("client_id", clientID)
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

	mat := CredentialMaterial{
		AccessToken:  tok.AccessToken,
		RefreshToken: tok.RefreshToken,
		TokenType:    tok.TokenType,
		IDToken:      tok.IDToken,
		ClientID:     p.ClientID,
		ClientSecret: p.ClientSecret,
		TokenURL:     p.TokenURL,
	}
	if mat.AccessToken == "" && tok.Key != "" {
		mat.APIKey = tok.Key
	}
	if mat.ActiveSecret() == "" {
		return CredentialMaterial{}, fmt.Errorf("%w: empty token returned", ErrOAuthExchangeFailed)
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
	form := url.Values{}
	form.Set("grant_type", "refresh_token")
	form.Set("refresh_token", mat.RefreshToken)
	clientID := strings.TrimSpace(mat.ClientID)
	if clientID == "" && mat.TokenURL == OpenAICodexTokenURL {
		clientID = OpenAICodexClientID()
	}
	if clientID != "" {
		form.Set("client_id", clientID)
	}
	if mat.ClientSecret != "" {
		form.Set("client_secret", mat.ClientSecret)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, mat.TokenURL, strings.NewReader(form.Encode()))
	if err != nil {
		return CredentialMaterial{}, ErrOAuthExchangeFailed
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("Accept", "application/json")

	resp, err := m.httpClient.Do(req)
	if err != nil {
		return CredentialMaterial{}, fmt.Errorf("%w: refresh request failed", ErrOAuthExchangeFailed)
	}
	defer resp.Body.Close()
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
		return CredentialMaterial{}, fmt.Errorf("%w: refresh status %d", ErrOAuthExchangeFailed, resp.StatusCode)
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
	if tok.ExpiresIn > 0 {
		exp := m.now().Add(time.Duration(tok.ExpiresIn) * time.Second)
		updated.ExpiresAt = &exp
	}
	if updated.ChatGPTAccountID == "" || updated.Email == "" || updated.PlanType == "" {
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
