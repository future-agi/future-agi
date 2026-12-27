package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// Selecting a connected account reserves an estimate against its caps. A token count uses no
// quota, and a Messages request can be refused after the account was selected: neither may keep
// the reservation, which would otherwise hold the account's caps until it expires.
func TestAnthropicRoutesReleaseAccountPoolReservation(t *testing.T) {
	const (
		org         = "org-anthropic-reservation"
		nativeModel = "claude-sonnet-4-5"
		chatModel   = "llama-3.3-70b"
	)
	for _, tc := range []struct {
		name, provider, model, path, body string
		wantStatus                        int
		wantBody                          string
		refused                           bool
	}{
		{
			name:       "count_tokens on a native Anthropic account",
			provider:   "anthropic",
			model:      nativeModel,
			path:       "/v1/messages/count_tokens",
			body:       `{"model":"` + nativeModel + `","messages":[{"role":"user","content":"hello"}]}`,
			wantStatus: http.StatusOK,
			wantBody:   `"input_tokens":17`,
		},
		{
			name:       "count_tokens the account's provider does not support",
			provider:   "groq",
			model:      chatModel,
			path:       "/v1/messages/count_tokens",
			body:       `{"model":"` + chatModel + `","messages":[{"role":"user","content":"hello"}]}`,
			wantStatus: http.StatusNotImplemented,
			wantBody:   "count_tokens is not supported for provider",
		},
		{
			name:       "messages refused after the account was selected",
			provider:   "groq",
			model:      chatModel,
			path:       "/v1/messages",
			body:       `{"model":"` + chatModel + `","max_tokens":1000,"messages":[{"role":"user","content":"hello"}]}`,
			wantStatus: http.StatusPaymentRequired,
			wantBody:   "managed_credits_insufficient",
			refused:    true,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := newKeyAuthRouteServer(t)
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if tc.wantStatus != http.StatusOK || r.URL.Path != tc.path {
					t.Errorf("unexpected upstream request to %s", r.URL.Path)
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"input_tokens":17}`)
			}))
			defer upstream.Close()
			orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
				"anthropic": {BaseURL: upstream.URL, APIFormat: "anthropic"},
				"groq":      {BaseURL: upstream.URL, APIFormat: "openai", Type: "groq"},
			}, false)
			t.Cleanup(orgCache.EvictAll)
			srv.handlers.orgProviderCache = orgCache
			srv.handlers.allowConfigBaseURLForOAuth = true
			if tc.refused {
				// Refuses the request after routing selected the account, before dispatch.
				srv.handlers.engine = pipeline.NewEngine(refusingCredits{})
			}

			_, key := srv.keyStore.Create("reservation-member", "alice", nil, nil, map[string]string{
				"org_id":  org,
				"user_id": "alice",
			})
			admin := accountpool.Caller{WorkspaceID: org, UserID: "admin", IsAdmin: true}
			// Any kept reservation, a one-token prompt included, fills this cap.
			const dailyCap = 1
			view, err := srv.accountPoolMgr.CreateAccount(admin, accountpool.CreateAccountRequest{
				Provider:         tc.provider,
				Label:            "Primary",
				AuthType:         accountpool.AuthTypeOAuth2,
				Scope:            accountpool.ScopeWorkspacePool,
				OAuthAccessToken: "oa-reservation-secret",
				Models:           []string{tc.model},
				DailyTokenCap:    dailyCap,
			})
			if err != nil {
				t.Fatalf("CreateAccount: %v", err)
			}
			fallbackOff := false
			if _, err := srv.accountPoolMgr.UpdatePolicy(admin, accountpool.UpdatePolicyRequest{FallbackToBYOK: &fallbackOff}); err != nil {
				t.Fatalf("UpdatePolicy: %v", err)
			}

			// A kept reservation refuses the second call with 429 account_pool_exhausted.
			for i := 1; i <= 2; i++ {
				req := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(tc.body))
				req.Header.Set("Authorization", "Bearer "+key)
				req.Header.Set("Content-Type", "application/json")
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				if w.Code != tc.wantStatus || !strings.Contains(w.Body.String(), tc.wantBody) {
					t.Fatalf("call %d = %d, want %d with %q; body=%s", i, w.Code, tc.wantStatus, tc.wantBody, w.Body.String())
				}
			}

			acct := &accountpool.Account{ID: view.ID, WorkspaceID: org, Provider: tc.provider, DailyTokenCap: dailyCap}
			id, ok := srv.accountPoolMgr.Quota().Reserve(acct, 1, 0)
			if !ok {
				t.Fatal("the request must release its reservation, so that the account has headroom again")
			}
			srv.accountPoolMgr.Quota().Release(id)
		})
	}
}
