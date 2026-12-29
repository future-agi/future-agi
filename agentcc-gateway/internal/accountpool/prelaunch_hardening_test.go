package accountpool

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TestFileStoreUpdateDoesNotResurrectDeletedAccount verifies P1 #1:
// atomic Update refuses to overwrite or resurrect a deleted account.
func TestFileStoreUpdateDoesNotResurrectDeletedAccount(t *testing.T) {
	store, err := NewFileStore("")
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	acct := &Account{
		ID:          "acct-1",
		WorkspaceID: "ws-1",
		Provider:    "openai",
		Label:       "Original",
		Models:      []string{"gpt-4o"},
	}
	if err := store.Put(acct); err != nil {
		t.Fatalf("Put: %v", err)
	}
	if !store.Delete("acct-1") {
		t.Fatalf("expected Delete to return true")
	}
	_, err = store.Update("acct-1", func(a *Account) error {
		a.Models = append(a.Models, "gpt-5")
		return nil
	})
	if err != ErrNotFound {
		t.Fatalf("Update on deleted account: got %v, want ErrNotFound", err)
	}
	if _, ok := store.Get("acct-1"); ok {
		t.Fatalf("deleted account was resurrected by Update")
	}
}

// TestOAuthRefreshLatestReReadsStoreAndDetachesContext verifies P1 #2:
//  1. A second caller that enters EnsureFreshTokenLatest after fresh tokens were persisted
//     does NOT re-send the already-rotated refresh token to the upstream token endpoint.
//  2. A cancelled caller context does NOT abort persisting rotated refresh tokens.
func TestOAuthRefreshLatestReReadsStoreAndDetachesContext(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var tokenCalls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := tokenCalls.Add(1)
		time.Sleep(40 * time.Millisecond)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"access_token":  "fresh-access-" + string(rune('0'+n)),
			"refresh_token": "fresh-refresh-" + string(rune('0'+n)),
			"expires_in":    3600,
		})
	}))
	defer srv.Close()

	mgr := NewOAuthManager(srv.Client())
	now := time.Now()
	expiring := now.Add(30 * time.Second)
	stored := CredentialMaterial{
		AccessToken:  "old-access",
		RefreshToken: "old-refresh",
		TokenURL:     srv.URL,
		ExpiresAt:    &expiring,
	}

	// Cancel caller context immediately; refresh must still complete and persist.
	cancelledCtx, cancel := context.WithCancel(context.Background())
	cancel()

	var persisted CredentialMaterial
	got, err := mgr.EnsureFreshTokenLatest(cancelledCtx, "acct-1", func() (CredentialMaterial, error) {
		return stored, nil
	}, func(updated CredentialMaterial) error {
		persisted = updated
		stored = updated
		return nil
	})
	if err != nil {
		t.Fatalf("EnsureFreshTokenLatest with cancelled ctx failed: %v", err)
	}
	if persisted.AccessToken == "" || got.AccessToken != persisted.AccessToken {
		t.Fatalf("expected persisted fresh token, got %+v", got)
	}
	if tokenCalls.Load() != 1 {
		t.Fatalf("expected 1 token endpoint call, got %d", tokenCalls.Load())
	}

	// Second call sees fresh stored token on re-read and must NOT hit token endpoint again.
	got2, err := mgr.EnsureFreshTokenLatest(context.Background(), "acct-1", func() (CredentialMaterial, error) {
		return stored, nil
	}, func(updated CredentialMaterial) error {
		t.Fatalf("unexpected persist on already-fresh token")
		return nil
	})
	if err != nil {
		t.Fatalf("second EnsureFreshTokenLatest failed: %v", err)
	}
	if got2.AccessToken != persisted.AccessToken {
		t.Fatalf("expected already-fresh token %q, got %q", persisted.AccessToken, got2.AccessToken)
	}
	if tokenCalls.Load() != 1 {
		t.Fatalf("expected still 1 token endpoint call, got %d", tokenCalls.Load())
	}
}

// The body of a request keeps no others waiting while its account gets a new token.
func TestATokenRefreshKeepsNoBodyWaiting(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })
	left := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-left:
		case <-time.After(5 * time.Second):
			t.Error("the body still has its turn while the token is refreshed")
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"access_token": "new", "refresh_token": "next", "expires_in": 3600})
	}))
	defer srv.Close()

	ctx := models.WithBodyLine(t.Context(), sync.OnceFunc(func() { close(left) }))
	soon := time.Now().Add(30 * time.Second)
	got, err := NewOAuthManager(srv.Client()).EnsureFreshTokenLatest(ctx, "acct-1", func() (CredentialMaterial, error) {
		return CredentialMaterial{AccessToken: "old", RefreshToken: "last", TokenURL: srv.URL, ExpiresAt: &soon}, nil
	}, nil)
	if err != nil || got.AccessToken != "new" {
		t.Fatalf("refresh = %q, %v, want the new token", got.AccessToken, err)
	}
}

// TestOAuthAdminCannotCompleteAnotherUsersFlow verifies P3 #7:
// even a workspace admin cannot consume/complete another user's pending OAuth state.
func TestOAuthAdminCannotCompleteAnotherUsersFlow(t *testing.T) {
	mgr := NewOAuthManager(nil)
	alice := Caller{WorkspaceID: "ws-1", UserID: "alice", IsAdmin: false}
	admin := Caller{WorkspaceID: "ws-1", UserID: "admin-bob", IsAdmin: true}

	start, err := mgr.StartAuthorization(alice, OAuthStartRequest{
		Provider:    "openrouter-oauth",
		Scope:       ScopePersonal,
		RedirectURI: "https://app.example.com/callback",
		ClientID:    "cid-1",
	})
	if err != nil {
		t.Fatalf("StartAuthorization: %v", err)
	}

	_, _, err = mgr.ConsumeAndExchange(context.Background(), admin, start.State, "auth-code-123")
	if err != ErrForbidden {
		t.Fatalf("admin completing alice's OAuth flow: got %v, want ErrForbidden", err)
	}
}

// TestHealthTotalsAreWorkspaceScoped verifies P3 #9:
// selections in workspace A are not leaked in workspace B's HealthSummary.
func TestHealthTotalsAreWorkspaceScoped(t *testing.T) {
	vault, err := NewVault("0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := NewFileStore("")
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Stop()

	wsA := Caller{WorkspaceID: "ws-a", UserID: "u-a", IsAdmin: true}
	wsB := Caller{WorkspaceID: "ws-b", UserID: "u-b", IsAdmin: true}

	if _, err := mgr.CreateAccount(wsA, CreateAccountRequest{
		Provider:         "openai",
		Label:            "A1",
		Scope:            ScopeWorkspacePool,
		AuthType:         AuthTypeOAuth2,
		OAuthAccessToken: "oa-test-aaaa1234",
		Models:           []string{"gpt-4o"},
	}); err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	if _, err := mgr.Select(context.Background(), wsA, SelectRequest{Model: "gpt-4o"}); err != nil {
		t.Fatalf("Select: %v", err)
	}

	hA, err := mgr.HealthSummary(wsA)
	if err != nil {
		t.Fatalf("HealthSummary A: %v", err)
	}
	hB, err := mgr.HealthSummary(wsB)
	if err != nil {
		t.Fatalf("HealthSummary B: %v", err)
	}
	if hA.TotalSelections != 1 {
		t.Fatalf("wsA TotalSelections: got %d, want 1", hA.TotalSelections)
	}
	if hB.TotalSelections != 0 {
		t.Fatalf("wsB TotalSelections leaked wsA traffic: got %d, want 0", hB.TotalSelections)
	}
}
