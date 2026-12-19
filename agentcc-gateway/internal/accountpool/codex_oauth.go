package accountpool

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strings"
)

const (
	// DefaultCodexAuthorizeURL is OpenAI's OAuth 2.0 PKCE authorize endpoint.
	DefaultCodexAuthorizeURL = "https://auth.openai.com/oauth/authorize"
	// DefaultCodexTokenURL is OpenAI's OAuth 2.0 token exchange/refresh endpoint.
	DefaultCodexTokenURL = "https://auth.openai.com/oauth/token"
	// DefaultCodexResponsesURL is OpenAI's ChatGPT Codex Responses backend endpoint.
	DefaultCodexResponsesURL = "https://chatgpt.com/backend-api/codex/responses"
	// DefaultCodexOriginator identifies this gateway transparently rather than impersonating a first-party CLI.
	DefaultCodexOriginator = "futureagi-gateway"
	codexOpenAIBetaHeader  = "responses=experimental"
)

// CodexSubscriptionEnabled reports whether OpenAI Codex subscription OAuth and
// routing are explicitly enabled via AGENTCC_CODEX_SUBSCRIPTION_ENABLED (default false).
func CodexSubscriptionEnabled() bool {
	v := strings.ToLower(strings.TrimSpace(os.Getenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED")))
	switch v {
	case "1", "true", "yes", "on":
		return true
	default:
		return false
	}
}

// IsExplicitCodexProvider reports whether provider or oauthProvider names a
// ChatGPT / Codex subscription provider (codex, openai-codex, chatgpt, openai-oidc).
func IsExplicitCodexProvider(provider, oauthProvider string) bool {
	for _, raw := range []string{provider, oauthProvider} {
		switch strings.ToLower(strings.TrimSpace(raw)) {
		case "codex", "openai-codex", "chatgpt", "openai-oidc":
			return true
		}
	}
	return false
}

// IsCodexProvider reports whether a (provider, oauthProvider) pair resolves to
// OpenAI Codex OAuth, matching IsCodexOAuthAccount / IsCodexOAuthProvider.
func IsCodexProvider(provider, oauthProvider string) bool {
	if IsExplicitCodexProvider(provider, oauthProvider) {
		return true
	}
	p := strings.ToLower(strings.TrimSpace(provider))
	op := strings.ToLower(strings.TrimSpace(oauthProvider))
	return p == "openai" && op == ""
}

// IsCodexAccount reports whether acct is a ChatGPT / OpenAI Codex subscription account.
// It is a superset of IsCodexOAuthAccount(acct, CredentialMaterial{}), ensuring every
// account routed to the ChatGPT Codex backend is governed by the Codex switch and
// personal-only scope/RBAC gates.
func IsCodexAccount(acct *Account) bool {
	if acct == nil {
		return false
	}
	if IsExplicitCodexProvider(acct.Provider, acct.OAuthProvider) || strings.TrimSpace(acct.ChatGPTAccountID) != "" {
		return true
	}
	return IsCodexOAuthAccount(acct, CredentialMaterial{})
}

// DefaultCodexScopes returns the default OAuth scopes for Codex accounts.
func DefaultCodexScopes() []string {
	return []string{"openid", "profile", "email", "offline_access"}
}

// DefaultCodexModels returns nil because Codex models must be discovered live
// rather than seeded from a hard-coded static catalog.
func DefaultCodexModels() []string {
	return nil
}

// PKCEPair holds a RFC 7636 S256 code verifier and challenge.
type PKCEPair struct {
	Verifier  string
	Challenge string
	Method    string
}

// GeneratePKCE generates a cryptographically random S256 PKCE verifier/challenge pair.
func GeneratePKCE() (PKCEPair, error) {
	buf := make([]byte, 32)
	if _, err := rand.Read(buf); err != nil {
		return PKCEPair{}, fmt.Errorf("generate pkce verifier: %w", err)
	}
	verifier := base64.RawURLEncoding.EncodeToString(buf)
	sum := sha256.Sum256([]byte(verifier))
	challenge := base64.RawURLEncoding.EncodeToString(sum[:])
	return PKCEPair{
		Verifier:  verifier,
		Challenge: challenge,
		Method:    "S256",
	}, nil
}

// CodexAuthorizeParams configures an OpenAI Codex OAuth PKCE authorization URL.
type CodexAuthorizeParams struct {
	AuthorizeURL   string
	ClientID       string
	RedirectURI    string
	State          string
	CodeChallenge  string
	Scopes         []string
	SimplifiedFlow bool
}

// BuildCodexAuthorizeURL builds an RFC 7636 OAuth 2.0 authorization URL for Codex.
func BuildCodexAuthorizeURL(p CodexAuthorizeParams) (string, error) {
	if strings.TrimSpace(p.ClientID) == "" {
		return "", errors.New("client_id is required")
	}
	if strings.TrimSpace(p.RedirectURI) == "" {
		return "", errors.New("redirect_uri is required")
	}
	if strings.TrimSpace(p.State) == "" || strings.TrimSpace(p.CodeChallenge) == "" {
		return "", errors.New("state and code_challenge are required")
	}
	base := strings.TrimSpace(p.AuthorizeURL)
	if base == "" {
		base = DefaultCodexAuthorizeURL
	}
	parsed, err := url.Parse(base)
	if err != nil {
		return "", fmt.Errorf("invalid authorize_url: %w", err)
	}
	scopes := p.Scopes
	if len(scopes) == 0 {
		scopes = DefaultCodexScopes()
	}
	q := parsed.Query()
	q.Set("response_type", "code")
	q.Set("client_id", strings.TrimSpace(p.ClientID))
	q.Set("redirect_uri", strings.TrimSpace(p.RedirectURI))
	q.Set("scope", strings.Join(scopes, " "))
	q.Set("state", strings.TrimSpace(p.State))
	q.Set("code_challenge", strings.TrimSpace(p.CodeChallenge))
	q.Set("code_challenge_method", "S256")
	q.Set("id_token_add_organizations", "true")
	q.Set("originator", DefaultCodexOriginator)
	if p.SimplifiedFlow {
		q.Set("codex_cli_simplified_flow", "true")
	}
	parsed.RawQuery = q.Encode()
	return parsed.String(), nil
}

// IsCodexOAuthProvider reports whether the provider/oauth_provider pair uses Codex OAuth.
func IsCodexOAuthProvider(provider, oauthProvider, authType string) bool {
	at := strings.ToLower(strings.TrimSpace(authType))
	if at != "oauth" && at != "oauth2" && at != "oauth_pkce" && at != "oidc" {
		return false
	}
	op := strings.ToLower(strings.TrimSpace(oauthProvider))
	if op == "openai-codex" || op == "openai-oidc" || op == "codex" || op == "chatgpt" {
		return true
	}
	p := strings.ToLower(strings.TrimSpace(provider))
	return (p == "codex" || p == "openai-codex") || (p == "openai" && op == "")
}

// ExtractChatGPTAccountID extracts the chatgpt_account_id claim from an OpenAI OAuth JWT
// without validating signatures (used purely for routing header enrichment after token exchange).
func ExtractChatGPTAccountID(jwtToken string) string {
	parts := strings.Split(strings.TrimSpace(jwtToken), ".")
	if len(parts) < 2 {
		return ""
	}
	payload, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return ""
	}
	var claims map[string]any
	if err := json.Unmarshal(payload, &claims); err != nil {
		return ""
	}
	if authObj, ok := claims["https://api.openai.com/auth"].(map[string]any); ok {
		if id, ok := authObj["chatgpt_account_id"].(string); ok && strings.TrimSpace(id) != "" {
			return strings.TrimSpace(id)
		}
	}
	if id, ok := claims["chatgpt_account_id"].(string); ok {
		return strings.TrimSpace(id)
	}
	return ""
}

// ApplyCodexUpstreamHeaders sets the required Authorization and ChatGPT Codex headers on req
// using DefaultCodexOriginator.
func ApplyCodexUpstreamHeaders(req *http.Request, accessToken, chatGPTAccountID string) {
	ApplyCodexUpstreamHeadersWithOriginator(req, accessToken, chatGPTAccountID, DefaultCodexOriginator)
}

// ApplyCodexUpstreamHeadersWithOriginator sets Authorization, originator, OpenAI-Beta,
// and optional chatgpt-account-id headers on req.
func ApplyCodexUpstreamHeadersWithOriginator(req *http.Request, accessToken, chatGPTAccountID, originator string) {
	if req == nil {
		return
	}
	if tok := strings.TrimSpace(accessToken); tok != "" {
		req.Header.Set("Authorization", "Bearer "+tok)
	}
	orig := strings.TrimSpace(originator)
	if orig == "" {
		orig = DefaultCodexOriginator
	}
	req.Header.Set("originator", orig)
	req.Header.Set("OpenAI-Beta", codexOpenAIBetaHeader)
	if acctID := strings.TrimSpace(chatGPTAccountID); acctID != "" {
		req.Header.Set("chatgpt-account-id", acctID)
	}
}
