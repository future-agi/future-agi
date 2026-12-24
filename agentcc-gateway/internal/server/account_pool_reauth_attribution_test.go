package server

import (
	"context"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

const (
	reauthAttrWorkspace = "ws-attr"
	reauthAttrAccount   = "acct-attr"

	// reauthAttr401 is the HTTP status a provider answers a credential it
	// rejects with.
	reauthAttr401 = 401
)

// newReauthAttributionHarness returns Handlers over a fresh account pool
// holding one OAuth account (reauthAttrAccount), and that pool's admin caller.
func newReauthAttributionHarness(t *testing.T) (*Handlers, *accountpool.Manager, accountpool.Caller) {
	t.Helper()
	vault, err := accountpool.NewVault("0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := accountpool.NewFileStore("")
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := accountpool.NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	ct, err := vault.Encrypt(reauthAttrWorkspace, reauthAttrAccount, accountpool.CredentialMaterial{AccessToken: "pool-token"})
	if err != nil {
		t.Fatalf("Encrypt: %v", err)
	}
	if err := store.Put(&accountpool.Account{
		ID:          reauthAttrAccount,
		WorkspaceID: reauthAttrWorkspace,
		OwnerUserID: "admin",
		Provider:    "openai",
		Label:       "pool",
		AuthType:    accountpool.AuthTypeOAuth2,
		Scope:       accountpool.ScopeWorkspacePool,
		Models:      []string{"gpt-4o-mini"},
		Priority:    1,
		Weight:      1,
		Ciphertext:  ct,
	}); err != nil {
		t.Fatalf("Put: %v", err)
	}
	caller := accountpool.Caller{WorkspaceID: reauthAttrWorkspace, UserID: "admin", IsAdmin: true}
	return &Handlers{accountPoolMgr: mgr}, mgr, caller
}

// reauthAttrRC is a request context routed to the pooled account, as
// selectAccountPoolProvider leaves it.
func reauthAttrRC() *models.RequestContext {
	return &models.RequestContext{
		Provider: "openai",
		Metadata: map[string]string{
			"billing_mode":              billingBYOK,
			"account_pool_id":           reauthAttrAccount,
			"account_pool_workspace_id": reauthAttrWorkspace,
		},
	}
}

// reauthAttrPoolInstance is a provider whose ID is the one the org provider
// cache gives the pooled account's instance (poolProviderCacheOrg).
func reauthAttrPoolInstance() providers.Provider {
	return &scriptedChatProvider{id: "openai_org_" + poolProviderCacheOrg(reauthAttrWorkspace, reauthAttrAccount, "pool-token")}
}

func reauthAttrFlagged(t *testing.T, mgr *accountpool.Manager, caller accountpool.Caller) bool {
	t.Helper()
	view, err := mgr.GetAccount(caller, reauthAttrAccount)
	if err != nil {
		t.Fatalf("GetAccount: %v", err)
	}
	return view.ReauthRequired
}

func providerStatusError(status int) error {
	return &models.APIError{Status: status, UpstreamStatus: status, ProviderStatus: status, Type: models.ErrTypeUpstream, Message: "upstream answered"}
}

// The pooled account's own 401 flags it; a 401 from a provider tried after
// it (a model fallback or failover hop, including the org's own instance of
// the same provider) never does.
func TestAccountPoolReauthOnlyOnOwnUpstream401(t *testing.T) {
	cases := []struct {
		name     string
		attempts []providers.Provider // in the order they were sent
		served   any                  // rc.ServedBy
		status   int                  // the explicit status a native handler passes
		err      error
		want     bool
	}{
		{
			name:     "pool account's own 401",
			attempts: []providers.Provider{reauthAttrPoolInstance()},
			err:      providerStatusError(reauthAttr401),
			want:     true,
		},
		{
			name:     "pooled Codex account's own 401",
			attempts: []providers.Provider{accountpool.NewCodexUpstreamProvider("pool-token", "chatgpt-acct", "", nil)},
			err:      providerStatusError(reauthAttr401),
			want:     true,
		},
		{
			name:     "fallback provider's 401 after the pool account",
			attempts: []providers.Provider{reauthAttrPoolInstance(), &scriptedChatProvider{id: "anthropic"}},
			err:      providerStatusError(reauthAttr401),
			want:     false,
		},
		{
			name:     "org's own instance of the same provider answers 401 after the pool account",
			attempts: []providers.Provider{reauthAttrPoolInstance(), &scriptedChatProvider{id: "openai_org_" + reauthAttrWorkspace}},
			err:      providerStatusError(reauthAttr401),
			want:     false,
		},
		{
			name:     "another pooled account's instance",
			attempts: []providers.Provider{&scriptedChatProvider{id: "openai_org_" + poolProviderCacheOrg(reauthAttrWorkspace, "acct-other", "pool-token")}},
			err:      providerStatusError(reauthAttr401),
			want:     false,
		},
		{
			name: "no attempt or answering instance recorded",
			err:  providerStatusError(reauthAttr401),
			want: false,
		},
		{
			name:   "native pass-through 401 answered by the pool account's instance",
			served: reauthAttrPoolInstance(),
			status: reauthAttr401,
			want:   true,
		},
		{
			name:   "native pass-through 401 answered by another instance",
			served: &scriptedChatProvider{id: "openai"},
			status: reauthAttr401,
			want:   false,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			h, mgr, caller := newReauthAttributionHarness(t)
			rc := reauthAttrRC()
			for _, p := range tc.attempts {
				noteAccountPoolAttempt(rc, p)
			}
			rc.ServedBy = tc.served
			h.recordAccountPoolStatusOutcome(context.Background(), rc, tc.status, tc.err)
			if got := reauthAttrFlagged(t, mgr, caller); got != tc.want {
				t.Fatalf("reauth_required = %v, want %v", got, tc.want)
			}
		})
	}
}

// A fallback provider's 429 never cools the pooled account down; the pooled
// account's own 429 does.
func TestAccountPoolCooldownOnlyOnOwnUpstreamStatus(t *testing.T) {
	h, mgr, _ := newReauthAttributionHarness(t)
	rc := reauthAttrRC()
	noteAccountPoolAttempt(rc, reauthAttrPoolInstance())
	noteAccountPoolAttempt(rc, &scriptedChatProvider{id: "anthropic"})
	h.recordAccountPoolOutcome(context.Background(), rc, providerStatusError(http.StatusTooManyRequests))
	if mgr.Quota().IsCooling(reauthAttrAccount) {
		t.Fatalf("pooled account cooling after a fallback provider's 429")
	}

	h, mgr, _ = newReauthAttributionHarness(t)
	rc = reauthAttrRC()
	noteAccountPoolAttempt(rc, reauthAttrPoolInstance())
	h.recordAccountPoolOutcome(context.Background(), rc, providerStatusError(http.StatusTooManyRequests))
	if !mgr.Quota().IsCooling(reauthAttrAccount) {
		t.Fatalf("pooled account not cooling after its own 429")
	}
}

// Usage a fallback provider served is never charged to the pooled account.
func TestAccountPoolUsageOnlyForOwnAnswer(t *testing.T) {
	served := func(rc *models.RequestContext, p providers.Provider) {
		noteAccountPoolAttempt(rc, p)
		rc.ServedBy = p
		rc.Metadata["cost"] = "0.01"
		rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 40, CompletionTokens: 10, TotalTokens: 50}}
	}

	h, mgr, caller := newReauthAttributionHarness(t)
	rc := reauthAttrRC()
	noteAccountPoolAttempt(rc, reauthAttrPoolInstance())
	served(rc, &scriptedChatProvider{id: "anthropic"})
	h.recordAccountPoolOutcome(context.Background(), rc, nil)
	view, err := mgr.GetAccount(caller, reauthAttrAccount)
	if err != nil {
		t.Fatalf("GetAccount: %v", err)
	}
	if view.Quota.DailyTokensUsed != 0 {
		t.Fatalf("daily_tokens_used = %d after a fallback provider served, want 0", view.Quota.DailyTokensUsed)
	}

	h, mgr, caller = newReauthAttributionHarness(t)
	rc = reauthAttrRC()
	served(rc, reauthAttrPoolInstance())
	h.recordAccountPoolOutcome(context.Background(), rc, nil)
	view, err = mgr.GetAccount(caller, reauthAttrAccount)
	if err != nil {
		t.Fatalf("GetAccount: %v", err)
	}
	if view.Quota.DailyTokensUsed != 50 {
		t.Fatalf("daily_tokens_used = %d after the pooled account served, want 50", view.Quota.DailyTokensUsed)
	}
}

func TestIsAccountPoolInstance(t *testing.T) {
	poolID := "openai_org_" + poolProviderCacheOrg(reauthAttrWorkspace, reauthAttrAccount, "pool-token")
	cases := []struct {
		name string
		p    any
		want bool
	}{
		{"pool instance", &scriptedChatProvider{id: poolID}, true},
		{"codex upstream", accountpool.NewCodexUpstreamProvider("t", "c", "", nil), true},
		{"gateway instance", &scriptedChatProvider{id: "openai"}, false},
		{"org instance", &scriptedChatProvider{id: "openai_org_" + reauthAttrWorkspace}, false},
		{"other account", &scriptedChatProvider{id: "openai_org_" + poolProviderCacheOrg(reauthAttrWorkspace, "acct-other", "pool-token")}, false},
		{"other workspace", &scriptedChatProvider{id: "openai_org_" + poolProviderCacheOrg("ws-other", reauthAttrAccount, "pool-token")}, false},
		{"short fingerprint", &scriptedChatProvider{id: poolID[:len(poolID)-1]}, false},
		{"non-hex fingerprint", &scriptedChatProvider{id: poolID[:len(poolID)-1] + "z"}, false},
		{"nil", nil, false},
	}
	for _, tc := range cases {
		if got := isAccountPoolInstance(tc.p, reauthAttrWorkspace, reauthAttrAccount); got != tc.want {
			t.Errorf("%s: isAccountPoolInstance = %v, want %v", tc.name, got, tc.want)
		}
	}
}
