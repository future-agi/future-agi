package accountpool

import (
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

// TestFailedOAuthExchangeLogsOnlyTheProviderStatus: a sign-in the provider
// refuses is a 502 without its reason. The log has the provider's HTTP status,
// and no word of its answer.
func TestFailedOAuthExchangeLogsOnlyTheProviderStatus(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	cases := []struct {
		name     string
		status   int // 0: the provider does not answer
		body     string
		wantsLog string
	}{
		{
			name:     "the provider refuses",
			status:   http.StatusUnauthorized,
			body:     `{"error":"provider-words status 299","error_description":"provider-words"}`,
			wantsLog: `"provider_status":"401"`,
		},
		{
			name:     "the provider answers without a token",
			status:   http.StatusOK,
			body:     `{"token_type":"provider-words"}`,
			wantsLog: `"provider_status":"200"`,
		},
		{
			name:     "the provider does not answer",
			wantsLog: `"provider_status":"none"`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer provider.Close()

			oauth := NewOAuthManager(provider.Client())
			mgr, err := NewManager(nil, nil, oauth, nil)
			if err != nil {
				t.Fatalf("NewManager: %v", err)
			}
			caller := Caller{WorkspaceID: "ws-1", UserID: "u-1", IsAdmin: true}
			h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return caller, nil })
			started, err := oauth.StartAuthorization(caller, OAuthStartRequest{
				Provider:    "custom-oidc",
				Scope:       ScopePersonal,
				ClientID:    "app-1",
				RedirectURI: "https://app.example.com/cb",
				AuthURL:     provider.URL + "/authorize",
				TokenURL:    provider.URL + "/token",
			})
			if err != nil {
				t.Fatalf("StartAuthorization: %v", err)
			}
			if tc.status == 0 {
				provider.Close()
			}

			logs := captureDefaultLog(t)
			w := httptest.NewRecorder()
			query := url.Values{"state": {started.State}, "code": {"code-not-in-the-log"}}
			h.OAuthCallback(w, httptest.NewRequest(http.MethodGet, "/v1/account-pools/oauth/callback?"+query.Encode(), nil))

			if code, message := poolErrorOf(t, w); w.Code != http.StatusBadGateway || code != "oauth_exchange_failed" || message != "OAuth token exchange failed" {
				t.Fatalf("unexpected answer %d: %s", w.Code, w.Body.String())
			}
			if !strings.Contains(logs.String(), tc.wantsLog) {
				t.Errorf("log = %q, want %s", logs.String(), tc.wantsLog)
			}
			for _, secret := range []string{"provider-words", "code-not-in-the-log", started.State} {
				if strings.Contains(logs.String(), secret) {
					t.Errorf("the log holds %q: %s", secret, logs.String())
				}
			}
		})
	}
}
