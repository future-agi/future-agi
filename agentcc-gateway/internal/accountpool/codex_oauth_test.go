package accountpool

import (
	"crypto/sha256"
	"encoding/base64"
	"net/http"
	"net/url"
	"testing"
)

func TestGeneratePKCE(t *testing.T) {
	pair, err := GeneratePKCE()
	if err != nil {
		t.Fatalf("GeneratePKCE failed: %v", err)
	}
	if pair.Method != "S256" {
		t.Fatalf("expected S256 method, got %q", pair.Method)
	}
	sum := sha256.Sum256([]byte(pair.Verifier))
	wantChallenge := base64.RawURLEncoding.EncodeToString(sum[:])
	if pair.Challenge != wantChallenge {
		t.Fatalf("challenge mismatch: got %q want %q", pair.Challenge, wantChallenge)
	}
}

func TestBuildCodexAuthorizeURL(t *testing.T) {
	raw, err := BuildCodexAuthorizeURL(CodexAuthorizeParams{
		ClientID:      "app_codex_test",
		RedirectURI:   "https://app.example.com/oauth/callback",
		State:         "state_123",
		CodeChallenge: "chal_abc",
	})
	if err != nil {
		t.Fatalf("BuildCodexAuthorizeURL failed: %v", err)
	}
	u, err := url.Parse(raw)
	if err != nil {
		t.Fatalf("invalid url: %v", err)
	}
	if u.Host != "auth.openai.com" || u.Path != "/oauth/authorize" {
		t.Fatalf("unexpected base URL: %s", raw)
	}
	q := u.Query()
	if q.Get("client_id") != "app_codex_test" || q.Get("code_challenge_method") != "S256" {
		t.Fatalf("missing expected PKCE query params: %v", q)
	}
	if q.Get("codex_cli_simplified_flow") != "" {
		t.Fatalf("expected codex_cli_simplified_flow to be omitted by default, got %q", q.Get("codex_cli_simplified_flow"))
	}

	optIn, err := BuildCodexAuthorizeURL(CodexAuthorizeParams{
		ClientID:       "app_codex_test",
		RedirectURI:    "https://app.example.com/oauth/callback",
		State:          "state_123",
		CodeChallenge:  "chal_abc",
		SimplifiedFlow: true,
	})
	if err != nil {
		t.Fatalf("BuildCodexAuthorizeURL(SimplifiedFlow) failed: %v", err)
	}
	uOpt, _ := url.Parse(optIn)
	if uOpt.Query().Get("codex_cli_simplified_flow") != "true" {
		t.Fatalf("expected codex_cli_simplified_flow=true when opted in, got %q", uOpt.Query().Get("codex_cli_simplified_flow"))
	}
}

func TestDefaultCodexModelsDoesNotSeedStaticList(t *testing.T) {
	if models := DefaultCodexModels(); len(models) != 0 {
		t.Fatalf("expected empty default codex models, got %v", models)
	}
}

func TestExtractChatGPTAccountID(t *testing.T) {
	header := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"RS256"}`))
	payload := base64.RawURLEncoding.EncodeToString([]byte(`{"https://api.openai.com/auth":{"chatgpt_account_id":"acct_codex_99"}}`))
	jwt := header + "." + payload + ".sig"

	if got := ExtractChatGPTAccountID(jwt); got != "acct_codex_99" {
		t.Fatalf("expected acct_codex_99, got %q", got)
	}
	if got := ExtractChatGPTAccountID("not-a-jwt"); got != "" {
		t.Fatalf("expected empty string for invalid token, got %q", got)
	}
}

func TestIsCodexOAuthProviderAndHeaders(t *testing.T) {
	if !IsCodexOAuthProvider("codex", "", "oauth") {
		t.Fatal("expected codex oauth to match")
	}
	if IsCodexOAuthProvider("codex", "", "api_key") {
		t.Fatal("expected api_key auth_type not to match codex oauth")
	}

	req, _ := http.NewRequest(http.MethodPost, DefaultCodexResponsesURL, nil)
	ApplyCodexUpstreamHeaders(req, "tok_abc", "acct_codex_99")
	if req.Header.Get("Authorization") != "Bearer tok_abc" {
		t.Fatalf("unexpected Authorization header: %q", req.Header.Get("Authorization"))
	}
	if req.Header.Get("chatgpt-account-id") != "acct_codex_99" {
		t.Fatalf("unexpected chatgpt-account-id header: %q", req.Header.Get("chatgpt-account-id"))
	}
	if req.Header.Get("originator") != DefaultCodexOriginator {
		t.Fatalf("unexpected originator header: got %q want %q", req.Header.Get("originator"), DefaultCodexOriginator)
	}
	if req.Header.Get("originator") == "codex_cli_rs" {
		t.Fatal("gateway must not impersonate codex_cli_rs by default")
	}

	customReq, _ := http.NewRequest(http.MethodPost, DefaultCodexResponsesURL, nil)
	ApplyCodexUpstreamHeadersWithOriginator(customReq, "tok_abc", "acct_codex_99", "custom-agent")
	if customReq.Header.Get("originator") != "custom-agent" {
		t.Fatalf("unexpected custom originator header: %q", customReq.Header.Get("originator"))
	}
}
