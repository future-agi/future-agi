package accountpool

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
)

// The reason of a provider's refusal reaches the caller of a usage refresh and
// of a model refresh as a status, a known code and the gateway's own words. The
// provider's message never does.
func TestRefusalOfAProviderIsNamedWithoutItsMessage(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	const token = "sk-ant-oat01-secret-of-alice"
	for name, tc := range map[string]struct {
		status int
		body   string
		want   string
	}{
		"organization": {403, `{"type":"error","error":{"type":"permission_error","message":"OAuth authentication is currently not allowed for this organization. ` + token + `"}}`,
			"HTTP 403 oauth_org_not_allowed: the provider does not accept a subscription sign-in for this account's organization; check its plan and billing"},
		"scope": {403, `{"type":"error","error":{"type":"permission_error","message":"OAuth token does not meet scope requirement user:profile ` + token + `"}}`,
			"HTTP 403 oauth_scope_missing: the sign-in lacks a permission; connect the account again"},
		"another 403":  {403, `{"error":{"type":"permission_error","message":"alice@example.com ` + token + `"}}`, "HTTP 403 permission_error"},
		"unknown type": {403, `{"error":{"type":"` + token + `","code":7,"message":"m"}}`, "HTTP 403"},
		"expired":      {401, `{"error":{"type":"authentication_error","message":"` + token + `"}}`, "HTTP 401 authentication_error: the provider no longer accepts the sign-in; connect the account again"},
		"text":         {500, `internal error ` + token, "HTTP 500"},
		"error text":   {503, `{"error":"` + token + `"}`, "HTTP 503"},
	} {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(tc.status)
				_, _ = io.WriteString(w, tc.body)
			}))
			defer srv.Close()
			mgr, err := NewManager(nil, nil, nil, nil)
			if err != nil {
				t.Fatal(err)
			}
			defer mgr.Stop()
			mgr.refreshClient = srv.Client()
			mgr.providerBaseOverrides = map[string]string{"anthropic": srv.URL, "anthropic-usage": srv.URL}
			caller := Caller{WorkspaceID: "ws", UserID: "alice", IsAdmin: true}
			view, err := mgr.CreateAccount(caller, CreateAccountRequest{Provider: "anthropic", AuthType: AuthTypeOAuth2, Scope: ScopePersonal, OAuthAccessToken: token})
			if err != nil {
				t.Fatal(err)
			}

			rec := httptest.NewRecorder()
			NewHTTPHandler(mgr, func(*http.Request) (Caller, error) { return caller, nil }).
				RefreshUsage(rec, httptest.NewRequest(http.MethodPost, "/v1/account-pools/"+view.ID+"/usage/refresh", nil))
			var answer struct {
				ProbeError string `json:"probe_error"`
			}
			if err := json.Unmarshal(rec.Body.Bytes(), &answer); err != nil {
				t.Fatal(err)
			}
			if want := "upstream usage probe failed: " + tc.want; answer.ProbeError != want {
				t.Errorf("probe_error = %q, want %q", answer.ProbeError, want)
			}

			acct, _ := mgr.store.Get(view.ID)
			_, err = mgr.discoverModels(context.Background(), acct, CredentialMaterial{AccessToken: token})
			if want := "upstream /models returned " + tc.want; err == nil || err.Error() != want {
				t.Errorf("models error = %v, want %q", err, want)
			}
			if strings.Contains(rec.Body.String()+err.Error(), "secret-of-alice") || strings.Contains(rec.Body.String()+err.Error(), "alice@") {
				t.Errorf("the provider's message is shown: %s, %v", rec.Body.String(), err)
			}
		})
	}
}

type tokenAnswer string

func (a tokenAnswer) RoundTrip(r *http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"application/json"}},
		Body: io.NopCloser(strings.NewReader(string(a))), Request: r}, nil
}

// An account shows the scopes that its sign-in was granted. A provider that
// does not name them, or names them in another form, leaves the ones asked for.
func TestAccountKeepsTheGrantedScopes(t *testing.T) {
	caller := Caller{WorkspaceID: "ws", UserID: "alice", IsAdmin: true}
	for name, tc := range map[string]struct {
		scope string
		want  []string // nil: those asked for
	}{
		"fewer than asked": {`,"scope":"user:inference"`, []string{"user:inference"}},
		"two":              {`,"scope":"user:inference  user:profile"`, []string{"user:inference", "user:profile"}},
		"comma":            {`,"scope":"a,b"`, []string{"a", "b"}},
		"not named":        {``, nil},
		"empty":            {`,"scope":" "`, nil},
		"null":             {`,"scope":null`, nil},
		"another form":     {`,"scope":["user:inference"]`, nil},
		"too many":         {`,"scope":"` + strings.Repeat("s ", maxOAuthScopes+1) + `"`, nil},
	} {
		t.Run(name, func(t *testing.T) {
			oauth := NewOAuthManager(&http.Client{Transport: tokenAnswer(`{"access_token":"sk-ant-oat01-x","refresh_token":"r","expires_in":3600` + tc.scope + `}`)})
			mgr, err := NewManager(nil, nil, oauth, nil)
			if err != nil {
				t.Fatal(err)
			}
			defer mgr.Stop()
			start, err := mgr.StartOAuthAuthorization(caller, OAuthStartRequest{Provider: "anthropic-oauth"})
			if err != nil {
				t.Fatal(err)
			}
			pending, mat, err := oauth.ExchangeCallback(context.Background(), caller, OAuthExchangeRequest{State: start.State, Code: "code"})
			if err != nil {
				t.Fatalf("sign-in: %v", err)
			}
			view, err := mgr.CreateAccountFromOAuth(pending, mat)
			if err != nil {
				t.Fatal(err)
			}
			want := tc.want
			if want == nil {
				want = start.Scopes
			}
			if len(want) == 0 || !slices.Equal(view.OAuthScopes, want) {
				t.Errorf("oauth_scopes = %v, want %v", view.OAuthScopes, want)
			}
		})
	}

	// Copilot reads the scopes that were asked for (hasModelsReadScope).
	p := &oauthPendingState{Provider: "github-models", Scopes: []string{"read:user", "models:read"}}
	(&oauthTokenResponse{Scope: json.RawMessage(`"read:user"`)}).keepGrantedScopes(p)
	if len(p.Scopes) != 2 {
		t.Errorf("GitHub scopes = %v, want those asked for", p.Scopes)
	}
}
