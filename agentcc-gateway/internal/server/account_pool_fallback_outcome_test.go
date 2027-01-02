package server

import (
	"context"
	"encoding/json"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

type stubFallbackOutcomeProvider struct {
	providers.Provider
	name string
	fn   func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)
}

func (p *stubFallbackOutcomeProvider) ID() string   { return p.name }
func (p *stubFallbackOutcomeProvider) Name() string { return p.name }
func (p *stubFallbackOutcomeProvider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return p.fn(ctx, req)
}
func (p *stubFallbackOutcomeProvider) ChatCompletionStream(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	return nil, nil
}
func (p *stubFallbackOutcomeProvider) Embedding(ctx context.Context, req *models.EmbeddingRequest) (*models.EmbeddingResponse, error) {
	return nil, nil
}
func (p *stubFallbackOutcomeProvider) Models() []string                      { return []string{"grok-4.5", "gpt-4o-mini"} }
func (p *stubFallbackOutcomeProvider) HealthCheck(ctx context.Context) error { return nil }
func (p *stubFallbackOutcomeProvider) Close() error                          { return nil }

func TestRunNonStreamRecordsPooled401And5xxBeforeModelFallback(t *testing.T) {
	for _, tc := range []struct {
		name        string
		status      int
		wantReauth  bool
		wantCooling bool
	}{
		{name: "pooled_401_marks_reauth_and_stops_selection", status: http.StatusUnauthorized, wantReauth: true},
		{name: "pooled_500_records_outcome_and_cooldown", status: http.StatusInternalServerError, wantCooling: true},
		{name: "pooled_502_records_outcome_and_cooldown", status: http.StatusBadGateway, wantCooling: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := newKeyAuthRouteServer(t)
			h := srv.handlers
			mgr := h.accountPoolMgr
			caller := accountpool.Caller{WorkspaceID: "ws-1", UserID: "user-1", IsAdmin: true}
			acct, err := mgr.CreateAccount(caller, accountpool.CreateAccountRequest{
				Provider:         "xai",
				AuthType:         accountpool.AuthTypeOAuth2,
				Scope:            accountpool.ScopePersonal,
				Label:            "Revoked Pooled Account",
				OAuthAccessToken: "oa-test-revoked-token-1234",
				Models:           []string{"grok-4.5"},
			})
			if err != nil {
				t.Fatalf("CreateAccount: %v", err)
			}

			// The pooled account's own instance, as selectAccountPoolProvider
			// builds it: only its outcome is recorded on the account.
			pooledProv := &stubFallbackOutcomeProvider{
				name: "xai_org_" + poolProviderCacheOrg(caller.WorkspaceID, acct.ID, "oa-test-revoked-token-1234"),
				fn: func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
					return nil, &models.APIError{
						Status:         tc.status,
						UpstreamStatus: tc.status,
						Message:        "upstream failed",
					}
				},
			}
			fallbackProv := &stubFallbackOutcomeProvider{
				name: "fallback-openai",
				fn: func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
					return &models.ChatCompletionResponse{
						ID:    "chatcmpl-fb",
						Model: "gpt-4o-mini",
						Choices: []models.Choice{{
							Index:   0,
							Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)},
						}},
					}, nil
				},
			}

			h.registry.RegisterProvider("fallback-openai", fallbackProv, []string{"gpt-4o-mini"})
			h.modelFallbacks.Store(routing.NewModelFallbacks(map[string][]string{
				"grok-4.5": {"gpt-4o-mini"},
			}))
			h.failover.Store(routing.NewFailover(config.FailoverConfig{
				Enabled:       true,
				MaxAttempts:   1,
				OnStatusCodes: []int{401, 500, 502},
			}, h.registry.Router(), nil, nil))

			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Request = &models.ChatCompletionRequest{Model: "grok-4.5"}
			rc.Model = "grok-4.5"
			rc.Provider = "xai"
			rc.Metadata["account_pool_id"] = acct.ID
			rc.Metadata["account_pool_workspace_id"] = caller.WorkspaceID
			rc.Metadata["key_type"] = "internal"

			_, err = h.runNonStream(context.Background(), rc, pooledProv, nil)
			if err != nil {
				t.Fatalf("expected fallback hop to succeed, got err=%v", err)
			}
			if !rc.Flags.FallbackUsed {
				t.Fatal("expected model fallback to have run")
			}

			view, err := mgr.GetAccount(caller, acct.ID)
			if err != nil {
				t.Fatalf("GetAccount: %v", err)
			}
			if view.Quota.LastStatusCode != tc.status {
				t.Fatalf("expected LastStatusCode=%d, got %d", tc.status, view.Quota.LastStatusCode)
			}
			if tc.wantReauth {
				if !view.ReauthRequired || view.Status != accountpool.StatusReauthRequired {
					t.Fatalf("expected account marked reauth_required, got reauth=%v status=%s", view.ReauthRequired, view.Status)
				}
				if _, selErr := mgr.Select(context.Background(), caller, accountpool.SelectRequest{Provider: "xai", Model: "grok-4.5"}); selErr == nil {
					t.Fatal("expected revoked account not to be picked again by Select")
				}
			}
			if tc.wantCooling {
				if !mgr.Quota().IsCooling(acct.ID) {
					t.Fatalf("expected account to enter cooldown after HTTP %d", tc.status)
				}
			}
		})
	}
}
